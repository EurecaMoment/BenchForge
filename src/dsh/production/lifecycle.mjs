import {checkpointedCaptureId} from '../tools/scene/capture/retained_watch.mjs';
import {stageName, stageSummary} from './stages.mjs';
import {waitWithSignal} from '../runtime/cancellation.mjs';
import {ProductionIncompleteError} from './errors.mjs';
import {currentReviewSnapshot, reviewSnapshot, reviewNotice, reviewChanges} from './review_snapshot.mjs';
import {sameWorkspacePath} from './receipts.mjs';

const collectionRecovery = (view, review) => Boolean(view.plan && view.run &&
  !['paused','needs_input','waiting_user','superseded'].includes(review?.state) &&
  (review?.stage==='S3' && review.state==='check_failed' ||
   ['S3','S4'].includes(view.stage) && ['needs_evidence','needs_repair','failed'].includes(view.state)));
const repairAction = '继续原计划和原运行。S3 审核为 check_failed 时调用 benchforge_stage_review(action=retry)，执行器会修复并复验。仍有缺项时按回执修订草稿账本，传 artifact=修订后的 JSONL 路径再 retry。正常采集回执为 needs_evidence 时读取 issues 和 shortfall，修正对应记录或补采缺失观测，再用 benchforge_pipeline_run 预检和正式提交，沿审核继续下一阶段。';
const productionNotices=new Set(['benchforge/production-resume','benchforge/production-check-failed',
  'benchforge/production-continue']);

/** Conversation policy; all facts come from the projection and domain receipts. */
/** 创建生产任务生命周期控制器，按会话协调复核、停止恢复、通知去重和宿主卸载。 */
export function createProductionLifecycle({projection,table,agents,readReview,advanceReview=readReview,createMessage,restoreAgent=async()=>undefined,reconcileCaptures=async()=>{},hasPendingWait=()=>false,reconcileRetained=async()=>{},waitingForCapture=()=>false,waitingForScenes=()=>false,waitingForPreparation=()=>false,captureBudget=()=>null,now=Date.now,
  schedule=(fn,delay)=>setTimeout(fn,delay),unschedule=clearTimeout,onError=()=>{},maxStopRecoveries=2,maxStopsWithoutProgress=8}) {
  const timers=new Map(), recoveryTimers=new Map(), queues=new Map(), reminders=new Map(), checks=new Map();
  const lifetime=new AbortController();
  let disposed=false;
  /** 将同一会话的状态变更串行排队；等待与执行均响应取消，完成后删除队列占用。 */
  const serialized=(id,operation,signal=lifetime.signal)=>{
    const previous=queues.get(id)||Promise.resolve();
    const next=waitWithSignal(previous,signal).catch(_priorFailure=>{signal?.throwIfAborted();}).then(()=>{signal?.throwIfAborted();return operation();});
    queues.set(id,next);
    const settled=next.finally(()=>{if(queues.get(id)===next)queues.delete(id);});
    return waitWithSignal(settled,signal);
  };
  /** 取得会话级检查信号，并与整个生命周期的取消信号合并。 */
  function checkSignal(id) {
    if(!checks.has(id))checks.set(id,{controller:new AbortController()});
    return AbortSignal.any([lifetime.signal,checks.get(id).controller.signal]);
  }
  /** 将当前轮次的取消信号绑定到后台检查，避免停止后的旧任务继续投递消息。 */
  function bindTurn(agent,signal) {
    if(!signal || checks.get(agent.id)?.signal===signal)return;
    const prior=checks.get(agent.id);
    prior?.detach?.();
    const controller=prior&&!prior.controller.signal.aborted?prior.controller:new AbortController();
    /** 停止该会话的检查和定时器，并持久化暂停状态供显式恢复使用。 */
    const abort=()=>{
      controller.abort(signal.reason);
      if(timers.has(agent.id))unschedule(timers.get(agent.id));
      timers.delete(agent.id);
      if(signal.reason?.kind!=='disposed'&&!disposed)void serialized(agent.id,async()=>{
        const record=table.get(agent.id);
        if(record)await table.put(agent.id,{...record,suspended:true,suspensionReason:'user_cancelled'});
      }).catch(error=>{if(!disposed)onError(error);});
    };
    signal.addEventListener('abort',abort,{once:true});
    checks.set(agent.id,{controller,signal,/** 解除旧轮次的取消监听，避免重复处理后续停止事件。 */ detach:()=>signal.removeEventListener('abort',abort)});
    if(signal.aborted)abort();
  }
  /** 读取该 Agent 会话当前的生产投影视图。 */
  const viewOf=agent=>projection.stateOf(agent.session).view;
  const exhaustedCapture=(agent,view)=>view.stage==='S2' && (view.capture_budget || captureBudget(agent));
  /** 构造带稳定通知键和业务事实的原生提示消息。 */
  const notice=(kind,key,text,facts={})=>createMessage({source:{kind,noticeKey:key,form:'notice',summary:text,...facts},content:[{type:'text',text}]});
  /** 检查下一轮或下一步收件箱是否已包含同一通知，避免重复投递。 */
  const inbox = agent => [...(agent.inbox?.nextTurn || []), ...(agent.inbox?.nextStep || [])];
  function pendingNotice(agent,key) {
    return inbox(agent).some(message=>message.source?.noticeKey===key);
  }

  function handledRelease(agent,state,record) {
    const {view}=state;
    if (view.state==='interrupted' && state.interruption==='disposed') return false;
    return view.review?.review_id===record.review.review_id && ['elapsed','continued'].includes(view.review.state) ||
      state.notices.includes(record.key) || pendingNotice(agent,record.key);
  }
  /** 为审核放行和新的失败诊断生成通知，供后台刷新和当前轮次共用。 */
  function reviewAction(agent,state,record,review) {
    const {view}=state;
    const facts=reviewNotice(review,view.review);
    if(!facts.review)return null;
    let key=record.key;
    if(review.state==='check_failed') {
      const diagnostic=review.check_failure;
      key+=':check-failed:'+JSON.stringify([facts.review.revision,diagnostic?.code,diagnostic?.error]);
      if(state.notices.includes(key)||pendingNotice(agent,key))return null;
      const action=collectionRecovery(view,review)?repairAction:
        '保留当前审核和已完成等待，修复产物后调用 benchforge_stage_review(action=retry)。';
      return notice('benchforge/production-check-failed',key,
        '阶段自检未通过。'+(diagnostic?.error||'请读取 benchforge_stage_review 当前检查结果')+'。'+action,facts);
    }
    if(!['elapsed','continued'].includes(review.state) || handledRelease(agent,state,record))return null;
    if(state.notices.includes(key)&&view.state==='interrupted'&&state.interruption==='disposed')
      key+=':disposal:'+state.interruptionSeq;
    if(state.notices.includes(key)||pendingNotice(agent,key))return null;
    return notice('benchforge/production-resume',key,
      '生产阶段通知（系统状态）：'+review.stage+' '+stageName(review.stage)+' 的审核已放行。'+
      (review.state==='elapsed'
        ? review.continuation_mode==='automatic' ? '阶段产物检查已通过。' : '三轮自检和等待已完成。'
        : '用户已要求继续，产物检查已通过。')+
      '处理已有用户指令，使用 benchforge_pipeline_run 继续同一个任务。'+
      '阶段含义：'+stageSummary()+'，S3 包含标注。workspace='+record.workspace+'；plan='+record.plan+
      '；run='+(record.run || '尚未创建')+'。沿用已完成阶段。',facts);
  }
  /** 按复核截止时间安排后台刷新；暂停、取消或卸载后不再设定定时器。 */
  function disarm(id) {
    if(timers.has(id))unschedule(timers.get(id));
    timers.delete(id);
  }
  function arm(id,record,minDelay=0) {
    disarm(id);
    if(disposed||checks.get(id)?.controller.signal.aborted||!record.review||record.suspended ||
        record.review.state==='waiting_user' && record.review.continuation_mode==='manual') return;
    const timer=schedule(()=>{
      timers.delete(id);
      return refresh(id).catch(error=>{if(!disposed&&!checks.get(id)?.controller.signal.aborted){onError(error);arm(id,table.get(id)||record,5000);}});
    },Math.max(minDelay,record.review.deadline*1000-now()));
    timer?.unref?.();timers.set(id,timer);
  }
  /** 在同会话队列内读取当前复核并更新持久化状态，只处理活动的父生产会话。 */
  async function observe(agent,signal=lifetime.signal) {
    if(disposed)return;
    signal=AbortSignal.any([lifetime.signal,signal]);
    if(!viewOf(agent).active || agent.session.header?.origin==='subagent')return;
    return serialized(agent.id,async()=>{
      const view=viewOf(agent);
      const prior=table.get(agent.id);
      let current=null;
      if(view.review && view.state!=='completed') {
        const readSignal=AbortSignal.any([signal,AbortSignal.timeout(3000)]);
        try {
          current=await waitWithSignal(readReview(view.workspace,agent.id,view.review.review_id,now(),readSignal),readSignal);
        } catch(error) {
          signal.throwIfAborted();
          if(error.code!=='BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE' && error.name!=='TimeoutError')throw error;
          // 观察失败不覆盖审核记录，工具准入仍独立核对后端。
          const sameReview = prior?.review?.review_id === view.review.review_id;
          const review = sameReview ? prior.review : view.review;
          if (review.state === 'waiting_user' && !(sameReview && prior.suspended)) {
            const pending = {sessionId:agent.id,workspace:view.workspace,plan:view.plan,run:view.run,
              revision:view.revision,review,key:agent.id+':'+review.review_id,suspended:false};
            if (!sameReview) await table.put(agent.id,pending);
            if (!timers.has(agent.id) || !sameReview) arm(agent.id,pending,1000);
          }
          return {reviewUnavailable:true};
        }
      }
      signal?.throwIfAborted();
      if(viewOf(agent).revision!==view.revision)return;
      const review=reviewSnapshot(current,view.review) || view.review;
      const key=review ? `${agent.id}:${review.review_id}` : '';
      const record={sessionId:agent.id,workspace:view.workspace,plan:view.plan,run:view.run,
        revision:view.revision,review,key,suspended:false,workflowState:view.state,
        waitState:view.state==='needs_evidence' ? 'evidence' :
          review?.state==='waiting_user' ? 'review' : undefined};
      // Tool-result projections can predate a backend round or user control.
      // Never replace the authoritative deadline with that older snapshot.
      const blocked=['paused','needs_input','superseded'].includes(current?.state) ||
        ['needs_plan_revision','failed','completed'].includes(view.state);
      if((blocked && !collectionRecovery(view,current) && review?.state!=='check_failed') ||
          exhaustedCapture(agent,view)) record.suspended=true;
      if(record.suspended) record.suspensionReason = exhaustedCapture(agent,view) ? 'capture_exhausted' :
        current?.state || view.state;
      if(prior?.key===key&&prior.suspended&&view.state==='interrupted') {
        record.suspended=true;
        record.suspensionReason=prior.suspensionReason || 'user_cancelled';
      }
      /** 忽略投影修订号来比较复核内容是否真正改变。 */
      const stable=value=>JSON.stringify(value && {...value,revision:0});
      if(stable(prior)===stable(record))return {...record,reviewReceipt:current};
      await table.put(agent.id,record);
      signal?.throwIfAborted();
      if (['elapsed','continued'].includes(review?.state) &&
          handledRelease(agent,projection.stateOf(agent.session),record)) disarm(agent.id);
      else arm(agent.id,record);
      return {...record,reviewReceipt:current};
    },signal);
  }
  /** 推进已登记复核并处理释放、暂停及输入要求，再按新状态决定是否通知或继续检查。 */
  async function refresh(id,{force=false}={}) {
    const signal=checkSignal(id);
    return serialized(id,async()=>{
      if(disposed)return false;
      const record=table.get(id);
      if(!record?.review||record.suspended)return false;
      const obsolete=agent=>{
        if(!agent)return false;
        const view=viewOf(agent);
        return view.state==='completed' || (view.plan && record.plan && !sameWorkspacePath(view.workspace,view.plan,record.plan)) ||
          (view.run && record.run && !sameWorkspacePath(view.workspace,view.run,record.run)) ||
          (view.review && view.review.review_id!==record.review.review_id &&
           view.review.review_id > record.review.review_id);
      };
      const retire=async()=>{await table.put(id,{...record,suspended:true});return false;};
      const live=agents.get(id);
      if(obsolete(live))return retire();
      if(!force && live && ['elapsed','continued'].includes(record.review.state) &&
        handledRelease(live,projection.stateOf(live.session),record))return false;
      const review=await waitWithSignal(advanceReview(record.workspace,id,record.review.review_id,now(),signal),signal);
      signal.throwIfAborted();
      if(obsolete(agents.get(id)))return retire();
      const updated={...record,review:reviewSnapshot(review,record.review) || record.review};
      if(['paused','needs_input','superseded'].includes(review.state)) {
        await table.put(id,{...updated,suspended:true});return false;
      }
      if(review.state==='waiting_user') {
        await table.put(id,updated);
        arm(id,updated,1000);return false;
      }
      const agent=agents.get(id)||await restoreAgent(id);
      signal.throwIfAborted();
      if(!agent||disposed)return false;
      if(obsolete(agent))return retire();
      const state=projection.stateOf(agent.session),view=state.view;
      if (exhaustedCapture(agent,view)) {
        await table.put(id,{...updated,suspended:true});return false;
      }
      if(view.state==='interrupted') {
        // Unload is recoverable; explicit user cancellation must remain stopped.
        if(state.interruption!=='disposed') {
          await table.put(id,{...record,suspended:true});return false;
        }
      }
      if(review.state==='check_failed') {
        const message=reviewAction(agent,state,record,review);
        // Persist the failed review before enqueue. A replacement host can derive
        // the same diagnostic key from the authoritative review until log commit.
        await table.put(id,updated);
        signal.throwIfAborted();
        if(obsolete(agent))return retire();
        if(message && !pendingNotice(agent,message.source.noticeKey) &&
            !projection.stateOf(agent.session).notices.includes(message.source.noticeKey)) {
          if(agent.status==='running')agent.steer(message);else agent.followup(message);
        }
        return false;
      }
      if(!['elapsed','continued'].includes(review.state))return false;
      await table.put(id,updated);
      if(['needs_evidence','needs_plan_revision','failed','completed'].includes(view.state))return false;
      await reconcileCaptures(agent,signal);
      signal.throwIfAborted();
      if(obsolete(agent))return retire();
      const current=projection.stateOf(agent.session);
      if(exhaustedCapture(agent,current.view))return false;
      const message=reviewAction(agent,current,record,review);
      if(!message)return agent.status==='running';
      if(agent.status==='running')agent.steer(message);else agent.followup(message);
      // A queued notice may be lost before its first step is committed. The inbox
      // and standard session events, not a prior enqueue, establish delivery.
      return true;
    },signal);
  }
  /** 在 Agent 进入下一步时核对审核，只附加可以执行的事件通知。 */
  async function preStep({agent,signal},next) {
    if(disposed)return next();
    bindTurn(agent,signal);
    const decision=await next();
    if(disposed)return decision;
    signal?.throwIfAborted();
    if(decision.kind!=='enter')return decision;
    const observed=await observe(agent,signal);
    if(disposed)return decision;
    signal?.throwIfAborted();
    const state=projection.stateOf(agent.session),view=state.view;
    const authoritative=reviewSnapshot(observed?.reviewReceipt,view.review);
    const messages=decision.messages.filter(message=>{
      const {kind, review:queuedReview, noticeKey}=message.source || {};
      if(kind==='benchforge/production-progress')return false;
      if(['benchforge/production-resume','benchforge/production-check-failed'].includes(kind) && queuedReview) {
        if(state.notices.includes(noticeKey) || !currentReviewSnapshot(view.review,queuedReview))return false;
        if(authoritative && (authoritative.review_id!==queuedReview.review_id ||
            authoritative.state!==queuedReview.state && !(['elapsed','continued'].includes(authoritative.state) &&
              ['elapsed','continued'].includes(queuedReview.state)) ||
            !currentReviewSnapshot(authoritative,queuedReview)))return false;
      }
      return view.state!=='completed' || !productionNotices.has(kind) ||
        message.source?.newRequest===true || message.source?.completedDelivery===true&&!view.delivered;
    });
    const result=messages.length===decision.messages.length?decision:{...decision,messages};
    const review=observed?.reviewReceipt;
    if(!review || review.state===view.review?.state || view.state==='completed' ||
        !view.active || view.workflowTurn!==view.turn || agent.status!=='running' || exhaustedCapture(agent,view))return result;
    // 准入消息尚未写入事件日志，优先沿用本步已经收到的审核或采集回执。
    if(messages.some(message=>message.source?.review || message.source?.capture))return result;
    if(!reviewChanges(view,reviewNotice(review,view.review)).review)return result;
    const message=reviewAction(agent,state,observed,review);
    if(message && ['elapsed','continued'].includes(review.state))disarm(agent.id);
    return message?{...result,messages:[...messages,message]}:result;
  }
  /** 结束轮次前核对实际生产与复核状态，对可恢复的未完成工作安排有界续接。 */
  async function stopping({agent,turn,signal}) {
    if(disposed)return;
    signal?.throwIfAborted();
    let state=projection.stateOf(agent.session);
    let view=state.view;
    if(!view.active||view.workflowTurn!==view.turn)return;
    if (view.pendingCaptures?.some(row=>checkpointedCaptureId(row.run)) && !hasPendingWait(agent))
      await reconcileRetained(agent);
    const ownedWait=hasPendingWait(agent)||waitingForCapture(agent);
    if(view.state!=='completed' && (ownedWait || waitingForScenes(agent,view) || waitingForPreparation(agent,view)))return;
    if(exhaustedCapture(agent,view))return;
    const observed=await observe(agent,signal);
    if(disposed)return;
    signal?.throwIfAborted();
    state=projection.stateOf(agent.session);
    view=state.view;
    if(view.state==='completed' && state.requestSeq && state.requestSeq>state.completedSeq) {
      const key=`${agent.id}:${state.requestAction || 'new'}-production:${state.requestSeq}`;
      if(!pendingNotice(agent,key) && reminders.get(agent.id)?.newRequest!==key) {
        reminders.set(agent.id,{...reminders.get(agent.id),newRequest:key});
        const action=state.requestAction==='append' ? '用户已追加生产要求。按追加要求修订当前计划，保留已有产物和正式证据，重新审核变更后的契约。' :
          '用户已新建生产任务。按新请求保存新的计划，沿新计划执行。';
        agent.steer(notice('benchforge/production-continue',key,action,{newRequest:true}));
      }
      return;
    }
    if(view.state==='completed' && view.delivered)return;
    if (view.state!=='completed' && inbox(agent).some(message=>{
      const {review,capture,kind}=message.source || {};
      return review && reviewChanges(view,message.source).review ||
        capture?.run_id && (capture.run_id===state.captureRun || view.pendingCaptures?.some(row=>row.run===capture.run_id)) ||
        kind==='benchforge/s2-receipts' && view.stage==='S2' || message.source?.preparationReady===true;
    })) return;
    if(observed?.reviewUnavailable) {
      const key=`${agent.id}:${turn}:review-unavailable`;
      const last=reminders.get(agent.id);
      if(last?.unavailable!==key && !state.notices.includes(key)) {
        reminders.set(agent.id,{...last,unavailable:key});
        agent.steer(notice('benchforge/production-continue',key,'阶段审核读取暂时失败，宿主会继续核对原审核。保留已有进展，等待回执并推进可独立执行的工作。'));
      }
      return;
    }
    const receipt=observed?.reviewReceipt;
    const changes=reviewChanges(view,reviewNotice(receipt,view.review));
    if (changes.review && changes.review.state!==view.review?.state &&
        ['elapsed','continued','check_failed'].includes(changes.review.state)) {
      const message=reviewAction(agent,state,observed,receipt);
      if (message) {
        if (['elapsed','continued'].includes(changes.review.state)) disarm(agent.id);
        agent.steer(message);
        return;
      }
    }
    view={...view,...changes};
    const review=view.review;
    const waiting=['waiting_user','paused','needs_input','check_failed','superseded'].includes(review?.state);
    const blocked=['needs_input','needs_evidence','needs_plan_revision','blocked','failed','paused'].includes(view.state);
    const visible=state.lastResponse?.visible ?? view.lastTextSeq>=0;
    const repairing=collectionRecovery(view,review);
    const preparingScenes=view.stage==='S2' && view.plan && view.run &&
      view.state==='needs_evidence' && !waiting;
    const reportOnly=!repairing && !preparingScenes && (waiting||blocked);
    if(reportOnly && visible)return;

    const pendingRuns=(view.pendingCaptures || []).map(row=>row.run).join(',');
    const retainedProgress=Object.entries(state.retainedProgress || {}).map(([run,status])=>run+'='+status).sort().join(',');
    const key=`${agent.id}:${turn}:${state.progressSeq || 0}:${view.state}:${view.stage}:${view.plan}:${view.run}:${view.completed}:${review?.review_id||0}:${review?.state||''}:${state.captureRun||''}:${pendingRuns}:${view.repairProgress||''}:${view.trajectoryProgress||0}${retainedProgress ? ':'+retainedProgress : ''}`;
    const last=reminders.get(agent.id);
    if(last?.stop===key && last.response===state.lastResponse?.seq)return;
    // Count retries written by older hosts that keyed the same progress by tool count.
    const committed=state.notices.filter(value=>value.startsWith(key+':recovery:') ||
      value.startsWith(key+':tools:') && value.includes(':recovery:')).length;
    const attempts=Math.max(committed,last?.stop===key?last.attempts||0:0);
    if(attempts && pendingNotice(agent,key+':recovery:'+attempts))return;
    const budget=reportOnly || view.state==='completed' ? 1 : Math.min(maxStopRecoveries,maxStopsWithoutProgress);
    if(attempts>=budget) {
      if(reportOnly || view.state==='completed' || visible && (repairing || preparingScenes))return;
      throw new ProductionIncompleteError(view.pendingCaptures?.length
        ? '后台跟踪未接管剩余运行：'+view.pendingCaptures.map(row=>row.run).join('、')+'。请按原编号恢复跟踪。'
        : `同一生产进度已自动续接 ${attempts} 次，暂无新的生产回执。已保留任务和产物，请查看实际缺项后继续。`);
    }
    reminders.set(agent.id,{...last,stop:key,response:state.lastResponse?.seq,attempts:attempts+1});
    const action=preparingScenes?
      '沿原 S2 作业协调场景队列。宿主给每个场景派一个正式子会话，子会话完成制作、提交和正式验收。父会话只协调槽位、保留具体阻塞并用原 runner 汇总正式回执。单个场景受阻时继续其他场景。':
      repairing?repairAction:waiting?'当前审核仍需等待或处理用户指令，向用户说明当前状态。':blocked?'如实说明当前阻塞、已保存产物和所需输入。':
      !view.plan?'使用已读合同保存计划草稿并调用 benchforge_pipeline_plan。':
        view.state==='completed'?'运行已完成。调用 present 交付产物并给出链接，然后结束本轮。':'沿已保存计划继续执行下一项未完成工作，沿用已完成阶段。';
    agent.steer(notice('benchforge/production-continue',`${key}:recovery:${attempts+1}`,
      `本轮收尾检查：当前生产状态=${view.state}。${action}`+
      (waiting||blocked&&!preparingScenes||view.state==='completed'?'':`本步直接发出真实工具调用，拿到结果后再汇报。沿用计划 ${view.plan || '（待保存）'}。`+
        (review && ['elapsed','continued'].includes(review.state)?`${review.stage} 审核已经放行，沿用原回执。 `:'')+
        '执行上一条进展中尚未执行的动作。若缺少参数，先用读取工具取得参数。非阻断警告按任务验收标准处理。'),
      {...reviewNotice(review,view.review),...(view.state==='completed'?{completedDelivery:true}:{})}));
  }
  /** Continue an output-limited production turn at the next clean request boundary. */
  function recoverOutputLimit(agent) {
    if(disposed || agent.status!=='idle' || agent.session.header?.origin==='subagent')return;
    const state=projection.stateOf(agent.session),{view}=state;
    const review=table.get(agent.id);
    if(!view.active || view.running || view.workflowTurn!==view.turn || view.stopReason!=='max-tokens' ||
      review?.suspended || [review?.review?.state,view.review?.state].some(status=>
        ['waiting_user','paused','needs_input','superseded','check_failed'].includes(status)) ||
      ['completed','needs_input','blocked','failed','paused','interrupted','waiting_capture'].includes(view.state) ||
      exhaustedCapture(agent,view) || hasPendingWait(agent) || waitingForCapture(agent) ||
      waitingForScenes(agent,view) || waitingForPreparation(agent,view) ||
      view.pendingCaptures?.length || agent.inbox?.nextTurn?.length || agent.inbox?.nextStep?.length)return;

    const progress=JSON.stringify([state.roundStartSeq,view.stage,view.plan,view.run,view.completed,view.repairProgress,view.trajectoryProgress,state.progressSeq || 0]);
    const prefix='output-limit:'+progress+':';
    const key=prefix+state.interruptionSeq;
    const last=reminders.get(agent.id);
    if(last?.outputLimit===key || state.notices.includes(key) ||
       state.notices.filter(value=>value.startsWith(prefix)).length>=maxStopRecoveries)return;
    reminders.set(agent.id,{...last,outputLimit:key});
    agent.followup(notice('benchforge/production-continue',key,
      '上一轮已达到模型输出上限，本轮生产仍未完成。沿原任务继续未完成的实际操作，不能把对话轮次结束报告成生产完成。先读取已有草稿和最近的工具回执，按校验结果修补并提交。已有正式计划时按原计划和作业 ID 续办。长内容分段写入并保存；每完成一项就提交真实回执，再执行下一项。只有正式生产回执证明目标配额全部完成并交付后，才能报告生产完成。'));
  }

  function recoverDisposedRun(agent) {
    const pending=()=>{
      const {view,interruption,interruptionSeq,requestSeq,completedSeq}=projection.stateOf(agent.session);
      if(disposed || agent.status!=='idle' || agent.session.header?.origin==='subagent' ||
         !view.active || !view.plan || !view.run || interruption!=='disposed')return;
      const delivery=view.state==='completed' && !view.delivered && !(requestSeq>completedSeq);
      const unfinished=view.state==='interrupted' && !view.review && !table.get(agent.id)?.suspended &&
        !view.pendingCaptures?.length && !hasPendingWait(agent) && !waitingForCapture(agent) &&
        !waitingForScenes(agent,view) && !waitingForPreparation(agent,view) && !exhaustedCapture(agent,view);
      if(!delivery && !unfinished)return;
      const key=`${agent.id}:${delivery?'delivery':'disposal'}:${interruptionSeq}`;
      if(!pendingNotice(agent,key) && !inbox(agent).some(message=>message.source?.kind==='user'))
        return {key,view,delivery};
    };
    if(recoveryTimers.has(agent.id) || !pending())return;
    const timer=schedule(async()=>{
      try {
        const recovery=pending();
        if(!recovery)return;
        const {key,view,delivery}=recovery;
        if(!delivery)await reconcileCaptures(agent,lifetime.signal);
        if(pending()?.key!==key)return;
        agent.followup(notice('benchforge/production-continue',key,delivery ?
          '原生产运行已完成，宿主重载打断了交付。读取原运行 '+view.run+
          ' 的正式产物，调用 present 补交并给出产物链接。' :
          '宿主重载打断了生产轮次。先读取原运行 '+view.run+
          ' 的正式状态和作业回执，使用原计划及原作业编号续办尚未完成的阶段。',
        delivery ? {completedDelivery:true} : {}));
      } catch(error) {
        if(!disposed)onError(error);
      } finally {
        recoveryTimers.delete(agent.id);
      }
    },0);
    timer?.unref?.();recoveryTimers.set(agent.id,timer);
  }
  /** 在 Agent 恢复后重新安排未暂停复核的检查，不在会话组合阶段直接驱动工作。 */
  async function resume(agent) {
    if(disposed)return;
    recoverDisposedRun(agent);
    const record=table.get(agent.id);
    // agent/created is composition time. Queue after creation, never drive it here.
    if(record?.review&&!record.suspended && (!['elapsed','continued'].includes(record.review.state) ||
      !handledRelease(agent,projection.stateOf(agent.session),record)))arm(agent.id,record);
  }
  /** 宿主启动后立即协调持久化的复核窗口，使过期记录获得一次及时检查。 */
  function start() {
    if(disposed)return;
    // Reconcile persisted/legacy windows immediately after host startup.
    for(const [id,record] of table.entries())arm(id,{...record,
      review:record.review && {...record.review,deadline:Math.min(record.review.deadline,now()/1000)}});
  }
  /** 显式解除会话复核的暂停状态，并立即刷新对应后台状态。 */
  async function changed(id) {
    const ready=await serialized(id,async()=>{
      const record=table.get(id);
      if(!record?.review)return false;
      await table.put(id,{...record,suspended:false});
      return true;
    });
    return ready ? refresh(id,{force:true}) : false;
  }
  return {observe,preStep,stopping,recoverOutputLimit,resume,start,refresh:changed,
    /** 取消全部生命周期任务、移除监听和定时器，并等待已排队操作结束。 */
    async dispose(){disposed=true;lifetime.abort(new DOMException('Production lifecycle unloaded','AbortError'));
      for(const check of checks.values()){check.detach?.();check.controller.abort(lifetime.signal.reason);}checks.clear();
      for(const timer of [...timers.values(),...recoveryTimers.values()])unschedule(timer);
      timers.clear();recoveryTimers.clear();await Promise.allSettled([...queues.values()]);},
  };
}

export const author = `在 S1 按用户能力目标和现有目录找测量缺口。选用已准入版本；需要新模板时调用 guide，按已注册算子与参数域保存 benchforge.template-proposal/v2，用 design 编译并保存返回的候选 ID、程序绑定和实测难度。填写协议锚点、测量差异、题面、公开参数、证据和拒收条件。每个模板绑定唯一确定性答案程序；reasoning_contract 的 critical_steps 必须实现 required_reasoning 并影响答案，每步绑定一个省略该步的可执行 shortcut。
用场景来源政策允许的验收证据保存样题 JSONL，绑定候选 ID 和程序。用 preview 在同一验收真值上复算正解和全部 shortcut，保留每个 shortcut 都被正式评分器判错的实例。安排可从公开题包判定的边界、目标变量变化和无关变量不变案例。工作区外的公开图像原样复制，证据继续绑定原始回执。闭环题保留底层动作与观测接口；每条 provenance.derivation.shortcut_actions 按 shortcut ID 记录独立执行的替代动作，须使底层任务成功、完整目标失败而省略约束后的目标成功。
同一候选按 blind、contract、holdout 顺序使用独立审查员。blind 和 holdout 提供 design、evidence 与公开题包；contract 使用同一盲答题包和私有合同。闭环审查员通过 benchforge_template_play 提交实做动作；admit 附成功、失败和同动作错误顺序三组对照。admit 复算后自动登记，S1 配额按返回的确切版本和 structural_band 分配。缺采集时先用已登记模板推进当前计划，取得正式证据后再为下一版 S1 准入。改变参数域、测量、证据或成功条件时重新准入；普通参数、主题和表述变化沿用已准入版本。
S4 可以用同一场景与真值生成多个已准入模板版本的题目。题面取 prompt_template 参数替换结果，答案由固定程序和验收真值复算，难度取程序实测档位。`;

export const rounds = {
  blind: `只读考生题包。逐题简述题意并独立作答，引用公开证据位置与解题依据。有影响结果的两种读法时分别说明。检查题干、候选顺序、格式和外观能否泄漏答案。冻结答卷，保持与标准答案、作者历史及私有材料隔离。`,
  contract: `根据冻结盲答、任务协议、私有答案、实际复算和候选项来源，核对题面、证据与评分的对象、空间量、参照、单位和边界。检查待测能力是否保持、新测量条件是否实质、答案是否唯一或允许合法多解、交互与干扰项是否可信。在同一证据上核对更短有效解法及各 omission 程序是否被正式评分器判错。只记录影响作答或引入额外阅读测量的表达问题。`,
  holdout: `只用未见的公开题包作答。逐题给出选择、证据位置、可答性与捷径；核对关键空间变量改变时答案改变，逐步省略会答错，无关外观、顺序和表述变化时答案保持。闭环题逐步执行并记录完成回合的动作。锁定答卷后由宿主对照程序答案。`,
};

export const reviewFormat = `在分配目录写 review.json，字段 verdict、answers、findings。verdict 为 pass 或 revise。answers 为 [{item_id, answer, evidence}]；blind 和 holdout 每题恰好一行，contract 可留空。findings 为 [{item_id, criterion, evidence, impact, fix, recheck}]；一次记录全部实质缺陷，pass 对应空 findings。按准备工具要求提交 manifest.json，聊天只报结论与产物路径。`;

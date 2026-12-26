"""Deterministic portable metrics shared with the standalone release."""
import json
import math
import re

# Trim, collapse whitespace and ignore case.
def normalized(value):
    return ' '.join(str(value).strip().casefold().split())


# Read sequences from lists, JSON arrays or delimited text.
def sequence(value):
    if isinstance(value,list):
        return value if all(type(part) in (str, int, float, bool) for part in value) else None
    if isinstance(value,str):
        try:
            parsed=json.loads(value)
            if isinstance(parsed,list):return sequence(parsed)
        except ValueError:pass
        return [v.strip() for v in re.split(r'[,;>\s]+',value.strip('[] ')) if v.strip()]
    return None


# Apply the declared metric, including single-answer envelopes.
def metric(item,pred):
    gold=item['answer']
    name=item.get('metric_id','exact_match')
    kind=item.get('answer_type','')
    # OpenAI-compatible respondents commonly wrap scalar/list answers. Recognize
    # only a single documented answer envelope; preserve structured JSON answers.
    if name!='json_field_accuracy' and isinstance(pred,dict) and set(pred)=={'answer'}:
        pred=pred['answer']
    if pred is None:
        return float(gold is None and name == 'exact_match')
    if name in ('set_f1','multi_choice_f1') or kind=='multi_choice':
        expected, actual = sequence(gold), sequence(pred)
        if expected is None or actual is None: return 0.0
        a={normalized(v) for v in expected};b={normalized(v) for v in actual}
        return 2*len(a&b)/(len(a)+len(b)) if a or b else 1.0
    if name=='pairwise_order_accuracy':
        a=sequence(gold);b=sequence(pred)
        if a is None or b is None or len(set(a))!=len(a) or len(set(b))!=len(b) or set(a)!=set(b):return 0.0
        positions = {value: index for index, value in enumerate(b)}
        pairs = len(a) * (len(a) - 1) // 2
        return sum(positions[x] < positions[y] for i,x in enumerate(a) for y in a[i+1:])/pairs if pairs else float(a==b)
    if name in ('order_exact_accuracy','ordered_exact') or kind=='ordered_list':
        a, b = sequence(gold), sequence(pred)
        return float(a is not None and b is not None and [normalized(v) for v in a]==[normalized(v) for v in b])
    if name in ('numeric_tolerance','pose_range','counting_accuracy') or kind=='number':
        if isinstance(gold, bool) or isinstance(pred, bool):
            return 0.0
        try:
            a,b=float(gold),float(pred)
            if not math.isfinite(a) or not math.isfinite(b):return 0.0
            error=abs(a-b)
            tolerance=float(item.get('tolerance',0))
            if name=='pose_range':
                decay = float(item.get('decay',20))
                if not math.isfinite(decay) or decay <= 0: return 0.0
                return 1.0 if error<=tolerance else max(0.0,1-(error-tolerance)/decay)
            if name=='counting_accuracy':return 1.0 if error==0 else 0.5 if error==1 else 0.0
            return float(error<=max(tolerance,float(item.get('relative_tolerance',0))*abs(a)))
        except (ValueError,TypeError,OverflowError):return 0.0
    if name=='json_field_accuracy':
        if isinstance(pred,str):
            try:pred=json.loads(pred)
            except ValueError:return 0.0
        if not isinstance(gold,dict) or not isinstance(pred,dict):return 0.0
        return sum(k in pred and json.dumps(pred[k],sort_keys=True)==json.dumps(v,sort_keys=True) for k,v in gold.items())/len(gold) if gold else float(not pred)
    if name=='traffic_light_action':
        if normalized(pred)==normalized(gold):return 1.0
        return 0.5 if normalized(pred) in ('stop','proceed') and normalized(gold) in ('stop','proceed') else 0.0
    if name in ('accuracy','exact_match','normalized_exact','order_exact_accuracy'):
        if name=='exact_match':return float(json.dumps(gold,sort_keys=True)==json.dumps(pred,sort_keys=True))
        return float(normalized(gold)==normalized(pred))
    raise ValueError(f'Unsupported deterministic metric {name}; provide an explicit metric plugin rather than silently using exact match')



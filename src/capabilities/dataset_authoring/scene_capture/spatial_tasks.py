"""Deterministic scene questions based on visible box-center measurements.

Adapted from the Apache-2.0 BenchClaw spatial-task generator. The original
template IDs, scoring contracts and candidate order are retained for replay.
"""
import itertools
import json
import math
import random
from collections import Counter
from pathlib import Path
from PIL import Image
from PIL import ImageDraw
from PIL import ImageFont

SCENE_TEMPLATE_IDS=('T021','T022','T023','T024','T025','T034','T035')
COLORS=['#e53935','#007fd4','#158238','#ad5700']


# Overlay object boxes, center dots, and letter labels on the original image, avoiding existing labels where possible.
def render(image_path,objects,path):
    image=Image.open(image_path).convert('RGB');draw=ImageDraw.Draw(image)
    size=max(10,min(24,round(min(image.size)*.035)))
    try:font=ImageFont.truetype('DejaVuSans-Bold.ttf',size)
    except OSError:font=ImageFont.load_default()
    occupied=[]
    for i,obj in enumerate(objects):
        x1,y1,x2,y2=obj['bbox'];color=COLORS[i];letter=chr(65+i)
        draw.rectangle((x1,y1,x2-1,y2-1),outline=color,width=max(1,round(size/8)))
        cx,cy=obj['center'];radius=max(2,round(size/7))
        draw.ellipse((cx-radius,cy-radius,cx+radius,cy+radius),fill=color,outline='white',width=1)
        box=draw.textbbox((0,0),letter,font=font);w=box[2]-box[0]+6;h=box[3]-box[1]+6
        proposals=[(x1,y1-h-2),(x1,y2+2),(x2-w,y1-h-2),(x1,y1+2)]
        candidates=[]
        for x,y in proposals:
            x=int(max(0,min(image.width-w,x)));y=int(max(0,min(image.height-h,y)))
            overlap=sum(max(0,min(x+w,b[2])-max(x,b[0]))*max(0,min(y+h,b[3])-max(y,b[1])) for b in occupied)
            candidates.append((overlap,x,y))
        _,x,y=min(candidates,key=lambda c:c[0]);occupied.append((x,y,x+w,y+h))
        draw.rectangle(occupied[-1],fill=color)
        draw.text((x+3-box[0],y+3-box[1]),letter,font=font,fill='white')
    path.parent.mkdir(parents=True,exist_ok=True);image.save(path)


# Generate position, distance, and ordering questions based on visible bounding box centers, preserving measurement basis and deterministic identifiers.
def generate_spatial(record,image_path,spec,output=None):
    requested=set(spec.template_ids) or {'T021','T023','T025','T034'}
    if requested-set(SCENE_TEMPLATE_IDS):
        raise ValueError('Supported BenchForge scene templates: '+','.join(SCENE_TEMPLATE_IDS))
    entities=record.data['entities'];width=entities['image_size']['width'];height=entities['image_size']['height']
    objects=[]
    for raw in entities['objects']:
        box=raw.get('bbox_2d',{}).get('xyxy');conf=raw.get('confidence',{}).get('value',0)
        if not box or conf<.5 or not raw.get('valid_for_question_generation',True):continue
        x1,y1,x2,y2=box
        if min(x2-x1,y2-y1)<3 or x1<0 or y1<0 or x2>width or y2>height:continue
        # Near-identical regions are not independent objects for a comparison.
        if any(_iou(box,o['bbox'])>.85 for o in objects):continue
        objects.append({'id':raw['object_id'],'bbox':box,'center':[(x1+x2)/2,(y1+y2)/2],
                        'range':raw.get('range_median_m'),'area':raw.get('mask',{}).get('area_px',0)})
    objects=sorted(objects,key=lambda o:(-o['area'],o['id']))[:32]
    rng=random.Random(str(spec.seed)+record.record_id);rng.shuffle(objects)
    pairs=list(itertools.combinations(objects,2));rng.shuffle(pairs)
    rows=[];counts=Counter();limit=max(8,min(spec.target_items*2,32))
    # Add a single question candidate that satisfies the quantity limit, saving the output contract and ground-truth derivation records.
    def add(tid,chosen,question,answer,kind='single_choice',values=None):
        if tid not in requested or counts[tid]>=limit:return
        counts[tid]+=1;iid=f'{record.record_id}_{tid}_v2_{counts[tid]:04d}'
        path=(Path(output) if output else Path('/replay'))/record.record_id/f'{iid}.png'
        if output is not None:render(image_path,chosen,path)
        choices={'A':'Yes','B':'No'} if len(chosen)==2 else {chr(65+i):'Marker'+chr(65+i) for i in range(len(chosen))}
        contract={'version':'spatial-v2','measure':'visible_bbox_center_px',
                  'objects':[o['id'] for o in chosen],'source_record':record.record_id}
        rows.append({'item_id':iid,'template_id':tid,'question':question,'options':choices,'answer':answer,'answer_type':kind,
            'image':str(path),'auxiliary_images':['original_rgb'],'derivation':'spatial-task/v2','task_contract':contract,
            'scoring':{'metric':'ordered_list_pairwise_accuracy' if kind=='ordering' else 'choice_exact/v1'},
            'capability_ids':['relative_position_2d'],
            'provenance':{'objects':chosen,'gt_values':values or {}}})
    words={'T021':(0,'Left Side',-1),'T022':(0,'Right Side',1),'T023':(1,'Above',-1),'T024':(1,'Below',1)}
    for a,b in pairs:
        chosen=[a,b]
        for tid,(axis,word,direction) in words.items():
            delta=a['center'][axis]-b['center'][axis]
            if abs(delta)>=.06*(width if axis==0 else height):
                add(tid,chosen,f'Compare the colored dots at the centers of annotation boxes A and B in the image: Is point A {word} point B?',
                    'A' if delta*direction>0 else 'B',values={'delta_px':delta})
    if len(objects)>=4:
        seen=set()
        for _ in range(limit*20):
            chosen=rng.sample(objects,4);key=tuple(sorted(o['id'] for o in chosen))
            if key in seen:continue
            seen.add(key)
            distance=[math.hypot(o['center'][0]-width/2,o['center'][1]-height/2) for o in chosen]
            order=sorted(range(4),key=lambda i:distance[i])
            if distance[order[1]]-distance[order[0]]>.04*min(width,height):
                add('T025',chosen,'Which colored dot at the center of a labeled box in the image is closest to the image center? Compare using straight-line distance in the image plane.',chr(65+order[0]),values={'distance_px':distance})
            for tid,axis,word in [('T034',0,'Left to Right'),('T035',1,'Top to Bottom')]:
                order=sorted(range(4),key=lambda i:chosen[i]['center'][axis]);values=[chosen[i]['center'][axis] for i in order]
                if min(b-a for a,b in zip(values,values[1:]))>.06*(width if axis==0 else height):
                    add(tid,chosen,f'Arrange colored dots at the center of annotation boxes according to {word}, and output a JSON list of corresponding letters.',[chr(65+i) for i in order],'ordering')
    return rows


# Compute the Intersection over Union (IoU) of two 2D boxes, protecting against zero-area denominators.
def _iou(a,b):
    area=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    return area/max(1,(a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-area)


# Greedily select candidates based on templates, sources, and answer coverage, removing equivalent comparisons without altering ground truth.
def select_diverse(candidates,target):
    """Greedy coverage across template, source and answer; never changes GT."""
    remaining=list(candidates);chosen=[];templates=Counter();sources=Counter();answers=Counter();used=set()
    while remaining and len(chosen)<target:
        remaining=[pair for pair in remaining if _signature(*pair) not in used]
        if not remaining:break
        # Prioritize candidates with less coverage of current templates, sources, and answers, sorting stably by question identifier.
        def priority(pair):
            row,record=pair;tid=row['template_id'];gold=json.dumps(row['answer'],sort_keys=True)
            return templates[tid],sources[record.record_id],answers[(tid,gold)],row['item_id']
        best=min(remaining,key=priority);remaining.remove(best);chosen.append(best)
        row,record=best;templates[row['template_id']]+=1;sources[record.record_id]+=1
        answers[(row['template_id'],json.dumps(row['answer'],sort_keys=True))]+=1;used.add(_signature(row,record))
    return chosen


# Group horizontal or vertical relationship questions that are inverses into the same comparison family.
def comparison_family(template_id):
    if template_id in {'T021', 'T022'}:
        return 'horizontal'
    if template_id in {'T023', 'T024'}:
        return 'vertical'
    return template_id


# Identify equivalent tasks using source frames, comparison families, and unordered object sets.
def _signature(row,record):
    # Reversed objects and reciprocal questions describe the same comparison.
    return record.record_id,comparison_family(row['template_id']),tuple(sorted(row['task_contract']['objects']))

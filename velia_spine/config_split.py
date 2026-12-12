"""Split legacy settings without losing the user's current tuning."""
import json, os
from pathlib import Path
GROUPS={
 '01_角色与显示': ('enabled','model','scale','sit_on_border'),
 '02_动画': ('animation','click_animation','sit_animation','standing_animation','walking_animation'),
 '03_自主行为': ('pet_enabled','allow_drag','autonomous_walk','pet_walk_speed','pet_wander_interval_ms','pet_turn_weight','pet_sit_weight','pet_sit_duration_ms'),
 '04_物理': ('ragdoll_enabled','ragdoll_base_animation'),
}
NOTES={'scale':'角色缩放比例；不改变源模型','pet_walk_speed':'行走速度（像素/秒）','pet_wander_interval_ms':'自主行为等待时间（毫秒）','pet_turn_weight':'转身相对权重，非固定百分比','pet_sit_weight':'坐下相对权重，非固定百分比','pet_sit_duration_ms':'坐姿持续时间（毫秒）','ragdoll_base_animation':'物理状态采用的基础姿态','model':'spinedisplay 内三件套的文件名前缀（不含扩展名）','sit_on_border':'是否坐在新闻板边缘'}
KEYS={k for keys in GROUPS.values() for k in keys}
def read(path):
    try:
        v=json.loads(path.read_text(encoding='utf-8-sig'));return v if isinstance(v,dict) else {}
    except (OSError,ValueError):return {}
def write(path,data):
    temp=path.with_suffix('.json.tmp');temp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf8');temp.replace(path)
def split(effects):
    effects=Path(effects);old=effects/'presets.json';preset=effects/'preset.json';quick=effects/'quickset.json'
    if preset.exists() or quick.exists() or not old.is_file():return
    raw=read(old)
    if not raw:return
    spine=raw.get('spinedisplay',{}); groups={}
    for label,keys in GROUPS.items():
        group={}
        for key in keys:
            if key in spine:
                group[key]=spine[key]
                if key in NOTES:group['_note_'+key]=NOTES[key]
        groups[label]=group
    advanced=dict(raw);advanced['spinedisplay']={k:v for k,v in spine.items() if k not in KEYS}
    write(preset,advanced);write(quick,{'spinedisplay':groups})
    # Original remains as a backup, never modified.
def merged(effects):
    effects=Path(effects);split(effects)
    raw=read(effects/'preset.json') or read(effects/'presets.json')
    base=dict(raw.get('spinedisplay',{})); quick=read(effects/'quickset.json').get('spinedisplay',{})
    for group in quick.values():
        if isinstance(group,dict):base.update({k:v for k,v in group.items() if k in KEYS})
    return {**raw,'spinedisplay':base}

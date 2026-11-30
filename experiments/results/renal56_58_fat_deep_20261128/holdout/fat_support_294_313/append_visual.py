from pathlib import Path
import json,csv,hashlib,sys
reg=Path(__file__).resolve().parent
cache=Path('experiments/.seg3d_cache/renal56_58_fat_deep_20261128/holdout').resolve()/'fat_support_294_313'
pid=int(sys.argv[1])
records=reg/'sequential_visual_review.json'
items=json.loads(records.read_text()) if records.exists() else []
assert pid==294+len(items)
pair=json.loads((cache/f'pair_{pid}.json').read_text())
if pair['paired']:
    l,r,post,note=sys.argv[2:]
    assert all(k in ('yes','no','uncertain') for k in [l,r,post])
else:l=r=post='unavailable';note=pair['reason']
row=dict(public_subject=pid,source_case=pair['case'],strict_three_way=pair['paired'],left_external_support=l,right_external_support=r,posterior_air_separated_object=post,eligible=all(v=='yes' for v in [l,r,post]),reason=note,pair_receipt_sha256=hashlib.sha256((cache/f'pair_{pid}.json').read_bytes()).hexdigest())
items.append(row);records.write_text(json.dumps(items,indent=2))
print(pid,row['eligible'],'eligible count',sum(a['eligible'] for a in items))

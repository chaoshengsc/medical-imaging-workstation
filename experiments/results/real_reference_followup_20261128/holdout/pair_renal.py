"""Pair identical held-out seed planes across local, fused, and raw-model kidney outputs."""
import argparse
import csv
import json
import statistics
from pathlib import Path


def read(path):
    with path.open() as stream:
        return list(csv.DictReader(stream))


def keyed(rows):
    result={}
    for r in rows:
        key=(r["case"],r["side"],float(r["seed_fraction"]))
        assert key not in result
        result[key]=r
    return result


def quantify(rows):
    tp,fp,fn=[sum(r[k] for r in rows) for k in ("tp","fp","fn")]
    return dict(n=len(rows),tp=tp,fp=fp,fn=fn,micro_dice=2*tp/(2*tp+fp+fn),micro_recall=tp/(tp+fn),
                macro_dice=statistics.mean(r["dice"] for r in rows),macro_recall=statistics.mean(r["recall"] for r in rows),
                mean_fp=fp/len(rows),lowest_dice=min(r["dice"] for r in rows),
                max_missed_inferior_mm=max(r["missed_inferior_mm"] for r in rows),
                max_missed_superior_mm=max(r["missed_superior_mm"] for r in rows),
                max_extra_inferior_mm=max(r["extra_inferior_mm"] for r in rows),
                max_extra_superior_mm=max(r["extra_superior_mm"] for r in rows),
                opposite_kidney_voxels=sum(r["opposite_kidney_voxels"] or 0 for r in rows))


def main():
    args=argparse.ArgumentParser(description=__doc__)
    for name in ("baseline","current","review","standalone","geometry","paired_csv","summary_json"):
        args.add_argument(name,type=Path)
    a=args.parse_args()
    old=keyed(read(a.baseline));new=keyed(read(a.current));rev=keyed(read(a.review));raw=read(a.standalone)
    net=keyed([r for r in raw if r["mode"]=="native_excluding_seed_plane"])
    full=[r for r in raw if r["mode"]=="native_full_volume"]
    spacing={r["case"]:float(r["affine_xyz_lps"][2][2]) for r in json.loads(a.geometry.read_text())["kits23"]}
    assert old.keys()==new.keys()==net.keys()==rev.keys()
    data={name:[] for name in ("local","model","fusion")}
    rows=[]
    for key,x in new.items():
        d,side,f=key;y=old[key];n=net[key]
        assert int(x["seed_slice_1based"])==int(y["seed_slice_1based"])==int(n["seed_slice_1based"])
        assert x["seed_voxels"]==y["seed_voxels"] and x["seed_reference_voxels"]==y["seed_reference_voxels"]
        row=dict(case=d,side=side,seed_fraction=f,seed_slice_1based=x["seed_slice_1based"],seed_voxels=x["seed_voxels"],spacing_z_mm=spacing[d])
        for label,rec,pfx in (("local",y,"nonseed_"),("model",n,""),("fusion",x,"nonseed_")):
            item={k:(int if k in ("tp","fp","fn") else float)(rec[pfx+k]) for k in ("tp","fp","fn","dice","recall")}
            for k in ("missed_inferior","missed_superior","extra_inferior","extra_superior"):
                item[k+"_mm"]=float(rec[k])*spacing[d] if rec[k] else None
            item["opposite_kidney_voxels"]=None if rec["opposite_kidney_voxels"]=="NA" else int(rec["opposite_kidney_voxels"])
            data[label].append(dict(case=d,side=side,seed=f,**item))
            row.update({label+"_"+k:v for k,v in item.items()})
        row["fusion_minus_local_dice"]=float(x["nonseed_dice"])-float(y["nonseed_dice"])
        row["fusion_minus_model_dice"]=float(x["nonseed_dice"])-float(n["dice"])
        row["used_model"]=rev[key]["used_model"]
        row["model_right_label_on_seed"]=rev[key]["model_right_label_on_seed"]
        row["model_left_label_on_seed"]=rev[key]["model_left_label_on_seed"]
        row["added_slice_indices_1based"]=rev[key]["added_slice_indices_1based"]
        row["trimmed_slice_indices_1based"]=rev[key]["trimmed_slice_indices_1based"]
        rows.append(row)
    with a.paired_csv.open("x",newline="") as stream:
        out=csv.DictWriter(stream,rows[0]);out.writeheader();out.writerows(rows)
    summary={"unit":"3 patients, all 6 referenced kidneys, three correlated manual seed positions. Matched Dice excludes the seed plane. Native model evaluated without a supplied seed; seed planes excluded for matched comparison. Endpoint distances from full proposals. Native model class labels 2 (right), 3 (left)."}
    for name,measured in data.items():
        summary[name]={str(f):quantify([k for k in measured if f=="all" or k["seed"]==f]) for f in ("all",.5,.25,.75)}
    summary["native_full_volume_macro_dice"]=statistics.mean(float(r["dice"]) for r in full)
    summary["native_full_volume_macro_recall"]=statistics.mean(float(r["recall"]) for r in full)
    for group,subset in (("all",rows),("primary",[r for r in rows if r["seed_fraction"]==.5])):
        ds=[r["fusion_minus_local_dice"] for r in subset]
        summary["paired_fusion_delta_"+group]={"gained":sum(v>1e-12 for v in ds),"lost":sum(v< -1e-12 for v in ds),
                                                 "identical_dice":sum(abs(v)<=1e-12 for v in ds),
                                                 "best_delta":max(ds),"worst_delta":min(ds)}
    with a.summary_json.open("x") as stream:json.dump(summary,stream,indent=2)


if __name__ == "__main__":
    main()

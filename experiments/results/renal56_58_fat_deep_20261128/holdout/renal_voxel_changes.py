"""Count changes at fixed native integer coordinates. Baseline scratch data stays in the ignored cache."""
import numpy as np
def diff_method(cache,variant,identity,name,mask,semantic,own,counts,changed):
    key=name.removeprefix(variant+"_")
    path=cache/"renal_mask_scratch"
    path.mkdir(exist_ok=True)
    f=path/(f"{identity['case']}-{identity['side']}-{identity['seed_fraction']}-{key}.npz")
    if variant=="baseline":
        np.savez_compressed(f,packed=np.packbits(mask,axis=2))
        return
    with np.load(f,allow_pickle=False) as archived:
        packed=archived["packed"]
    gc,pc,tc,oc=counts
    for k,plane in enumerate(mask):
        prev=np.unpackbits(packed[k],axis=1,count=mask.shape[2]).astype(bool)
        curr=plane!=0
        if np.array_equal(prev,curr):continue
        new=curr&~prev
        removed=prev&~curr
        ref=semantic[k,:,own]
        new_tp=int(np.count_nonzero(new[:,own]&(ref!=0)))
        lost_tp=int(np.count_nonzero(removed[:,own]&(ref!=0)))
        new_fp=int(np.count_nonzero(new))-new_tp
        lost_fp=int(np.count_nonzero(removed))-lost_tp
        ntp,nfp,nfn=int(tc[k]),int(pc[k]-tc[k]),int(gc[k]-tc[k])
        tissue={}
        for value,tag in ((1,"parenchyma"),(2,"tumor"),(3,"cyst")):
            exact=ref==value
            btp=int(np.count_nonzero(prev[:,own]&exact));atp=int(np.count_nonzero(curr[:,own]&exact));n=int(exact.sum())
            tissue.update({tag+"_reference":n,tag+"_old_tp":btp,tag+"_old_fn":n-btp,tag+"_new_tp":atp,tag+"_new_fn":n-atp,
                          tag+"_gained_tp":int(np.count_nonzero(new[:,own]&exact)),tag+"_lost_tp":int(np.count_nonzero(removed[:,own]&exact))})
        changed.append(dict(**identity,**tissue,mode=key,source_1based=k+1,reference_voxels=int(gc[k]),new_tp=ntp,new_fp=nfp,new_fn=nfn,
            old_tp=ntp-new_tp+lost_tp,old_fp=nfp-new_fp+lost_fp,old_fn=nfn+new_tp-lost_tp,gained_tp=new_tp,lost_tp=lost_tp,
            added_fp=new_fp,removed_fp=lost_fp,gained_tumor=int(np.count_nonzero(new[:,own]&(ref==2))),
            lost_tumor=int(np.count_nonzero(removed[:,own]&(ref==2)))))

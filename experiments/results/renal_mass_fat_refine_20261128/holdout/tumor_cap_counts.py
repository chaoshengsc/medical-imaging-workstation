"""Per-region tumor coverage from a whole-kidney output. Does not reinterpret normal kidney as a tumor FP."""
import numpy as np
def tumor_cap(mask,zz,semantic,own,native_labels,side,qualification):
    out=dict(target_side=qualification[side],cohort_stratum="upper_pole_tumor" if qualification[side] else "contralateral_control")
    for name,indices in (("tip",zz[-1:]),("penult",zz[-2:-1]),("last_two",zz[-2:])):
        tumor_tp=ref_n=external_fp=on_normal=0
        for k in indices:
            selected=np.isin(mask[k],native_labels) if native_labels is not None else mask[k]!=0
            ref=semantic[k,:,own]
            tumor=ref==2
            ref_n+=int(np.count_nonzero(tumor))
            tumor_tp+=int(np.count_nonzero(selected[:,own]&tumor))
            any_tp=int(np.count_nonzero(selected[:,own]&(ref!=0)))
            on_normal+=any_tp-int(np.count_nonzero(selected[:,own]&tumor))
            external_fp+=int(np.count_nonzero(selected))-any_tp
        for field,value in (("tumor_ref",ref_n),("tumor_tp",tumor_tp),("tumor_fn",ref_n-tumor_tp),("tumor_recall",tumor_tp/ref_n if ref_n else None),("elsewhere_in_reference_kidney",on_normal),("outside_target_kidney_fp",external_fp)):
            out[name+"_"+field]=value
    return out

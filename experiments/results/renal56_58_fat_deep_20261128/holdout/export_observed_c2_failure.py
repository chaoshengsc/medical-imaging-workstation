"""Re-export the two-or-more changed source planes from the exact disclosed reconstruction and cached model."""
from pathlib import Path
import sys,json,csv,hashlib
import numpy as np,nibabel as nib
from scipy import ndimage as ndi
from PIL import Image,ImageDraw
reg=Path(__file__).resolve().parent
sys.path.insert(0,str(reg.parents[1]/'real_reference_poles_deep_20261128/holdout'))
from score_renal_poles import seed_plane
from frozen_repair_import import load_renal,observe_evidence
from experiments.real_reference_validation.holdout.audit_kidney import read
data=Path(sys.argv[1]);out=Path(sys.argv[2]);case=sys.argv[3];percent=float(sys.argv[4]);side='right'
store=data/'triggered_review'/f'{case}_{int(percent*100)}';store.mkdir(exist_ok=True,parents=True)
g=next(a for a in json.loads((data/'kidney_preflight.json').read_text()) if a['case']==case);shape=tuple(g['shape']);aff=np.array(g['affine']);folder=data/'kits23'/case
release=json.loads((out/'renal_release.json').read_text());al=load_renal(Path('experiments/.seg3d_cache/renal56_58_fat_deep_20261128/holdout').parent/'original/packages/candidate2',release['packages']['candidate']);ev=observe_evidence(al)
ct=read(folder/'imaging.nii.gz',shape,nib.load(folder/'imaging.nii.gz').dataobj.dtype);seg=read(folder/'segmentation.nii.gz',shape,np.uint8);own=slice(None,g['split']);gt=seg[:,:,own]!=0;occ=np.flatnonzero(gt.any(axis=(1,2)));z=int(occ[round((len(occ)-1)*percent)])
def sig(file):return hashlib.sha256(file.read_bytes()).hexdigest()
with np.load(data/'model_cache'/f'{case}.npz') as n:
 model=n['labels']; assert str(n['source_sha256'])==sig(folder/'imaging.nii.gz');np.testing.assert_array_equal(n['affine'],aff)
result=al.propose_renal_with_reference(ct,seed_plane(gt,z,shape,own),z,affine=aff,organ_labels=model)
assert result.used_hypodense_lobe and ev['observed_calls']=={'dark_renal_lobe':1}
with np.load(data/'renal_mask_scratch'/f'{case}-{side}-{percent}-default.npz') as a:old=np.unpackbits(a['packed'],axis=-1,count=shape[-1]).astype(bool)
new=result.mask!=0;planes=np.flatnonzero(np.any(old!=new,axis=(1,2)))
assert len(ev['ct_attached_low_density_lobe_z0'])>0
ref=seg.copy();ref[:,:,g['split']:]=0
rows=[];checks={int(v['source_1based']):v for v in csv.DictReader((out/'renal_changed_voxels.csv').open()) if v['case']==case and v['side']==side and v['mode']=='default' and float(v['seed_fraction'])==percent}
assert set(planes+1)==set(checks)
for i in planes:
 d=old[i]&~new[i];add=new[i]&~old[i]
 nums=dict(tumor_lost_tp=int((d&(ref[i]==2)).sum()),parenchyma_lost_tp=int((d&(ref[i]==1)).sum()),removed_fp=int((d&(ref[i]==0)).sum()),added_fp=int((add&(ref[i]==0)).sum()),gained_tp=int((add&(ref[i]!=0)).sum()),lost_tp=int((d&(ref[i]!=0)).sum()))
 assert all(int(checks[i+1][k])==w for k,w in nums.items())
 rows.append(dict(source1=int(i+1),old=int(old[i].sum()),new=int(new[i].sum()),**nums))
path=store/'native_arrays.npz'
with path.open('xb') as fp:np.savez_compressed(fp,hu=ct[planes],affine_lps=aff,source1=planes+1,seed_source1=z+1,old=old[planes],new=new[planes],prior=model[planes],human_tissue=ref[planes],sourceCT_sha256=sig(folder/'imaging.nii.gz'),release_sha256=sig(out/'renal_release.json'))
def boundary(m):return m^ndi.binary_erosion(m)
m=(ref[planes]!=0)|old[planes]|new[planes];ys,xs=np.nonzero(np.any(m,axis=0));x0,x1=max(0,xs.min()-15),min(shape[2],xs.max()+16);y0,y1=max(0,ys.min()-15),min(shape[1],ys.max()+16);box=(x0,y0,x1,y1)
w,h=x1-x0,y1-y0;canvas=Image.new('RGB',(w*4,(h+20)*len(planes)+35),'black');draw=ImageDraw.Draw(canvas)
for j,i in enumerate(planes):
 gray=np.round(np.clip((ct[i].astype(float)+120)/380,0,1)*255).astype('uint8');base=np.repeat(gray[...,None],3,axis=2);t=ref[i]
 for a,name in enumerate(('CT / human tumor','Old mask','Candidate2 mask','Voxel changes')):
  v=base.copy()
  if a==0:v[boundary(t==2)]=[255,75,80];v[boundary((t!=0)&(t!=2))]=[90,199,245]
  if a==1:v[boundary(old[i])]=[255,210,35]
  if a==2:v[boundary(new[i])]=[130,240,95]
  if a==3:
   d=old[i]&~new[i];add=new[i]&~old[i]
   for region,color in [(d&(t==2),[240,50,82]),(d&(t==1),[245,180,55]),(d&(t==0),[70,170,255]),(add&(t==0),[159,68,230]),(add&(t!=0),[66,232,137])]:
    v[region]=(.35*v[region]+.65*np.asarray(color)).astype('uint8')
  canvas.paste(Image.fromarray(v).crop(box),(a*w,j*(h+20)+20));draw.text((a*w+3,j*(h+20)+3),f'z{i+1} {name}',fill='white')
draw.text((3,(h+20)*len(planes)+3),'Removed: red tumor, amber parenchyma, blue extra-renal. Added: purple extra-renal, green true kidney.',fill='white')
img=store/'paired_native_planes.png';canvas.save(img)
receipt=dict(case=case,side=side,fraction=percent,seed_1based=z+1,case_source_sha256=sig(folder/'imaging.nii.gz'),candidate_manifest_sha256=release['manifest_sha256'],observed_fresh_product_call=ev,roundtrip_matches_original_scored_deltas=True,layers=rows,arrays_path=str(path.resolve()),arrays_sha256=sig(path),figure_path=str(img.resolve()),figure_sha256=sig(img))
(out/f'{case}_{int(percent*100)}_direct_replay.json').open('x').write(json.dumps(receipt,indent=2));print(case,percent,img,flush=True)

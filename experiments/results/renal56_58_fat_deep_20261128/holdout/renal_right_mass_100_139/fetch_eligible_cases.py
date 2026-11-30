"""Fetch only prescreened patients, verify official digests, preserve original-grid references."""
from pathlib import Path
import argparse,concurrent.futures,csv,hashlib,json,os,re,subprocess,sys
from select_upper_mass import fetch,member,REV
HF="65f1f295873a326230153c7e1de0c7dba10f0b29";ds="neheller/KiTS-Challenge-Imaging"
def main(p,r):
    selection=json.loads((r/'renal_label_selection.json').read_text());cases=selection['eligible_patients']
    tree=json.loads((p/'source_git_tree.json').read_text());official={v['path']:v for v in tree['tree'] if v['type']=='blob'}
    desc=member(official["dataset/kits23.json"],p);meta=json.loads(desc.read_text());print('author metadata keys',list(meta[0])[:65],flush=True)
    assert len(meta)==len(set(v["case_id"] for v in meta)) and all(c in {v["case_id"] for v in meta} for c in cases)
    registry=p/'hf_images_metadata.json';fetch(f'https://huggingface.co/api/datasets/{ds}/tree/{HF}/images?limit=1000',registry,10000000)
    images={i['path']:i for i in json.loads(registry.read_text())};image_sha=lambda c:images['images/'+c+'.nii.gz']['lfs']['oid']
    prior={image_sha(f"case_{i:05d}") for i in range(100)};new=[image_sha(c) for c in cases]
    assert 0<len(cases)<=2 and len(set(new))==len(cases) and not prior.intersection(new)
    kd=p/'kits23';kd.mkdir(exist_ok=True)
    jobs=[]
    for c in cases:
        entry=images["images/"+c+".nii.gz"]
        jobs.append((c,"imaging.nii.gz",entry['size'],entry['lfs']['oid'],'sha256',f'https://huggingface.co/datasets/{ds}/resolve/{HF}/images/{c}.nii.gz',None))
        base='dataset/'+c+'/';accepted=[v for k,v in official.items() if k==base+"segmentation.nii.gz" or k.startswith(base+'instances/kidney_instance-') and k.endswith('.nii.gz')]
        assert len(accepted)>1
        for v in accepted:jobs.append((c,Path(v['path']).name,v['size'],v['sha'],'git_blob_sha1','https://raw.githubusercontent.com/neheller/kits23/'+REV+'/'+v['path'],v))
    def run(j):
        c,n,size,sig,mode,url,v=j;d=kd/c;d.mkdir(exist_ok=True);f=d/n
        if v:
            original=member(v,p)
            if not f.exists():os.link(original,f)
        else:fetch(url,f,size+1)
        assert f.stat().st_size==size
        h=hashlib.sha256();g=hashlib.sha1(f'blob {size}\0'.encode())
        with f.open('rb') as source:
            for block in iter(lambda:source.read(1<<20),b''):h.update(block);g.update(block)
        assert (h.hexdigest() if mode=='sha256' else g.hexdigest())==sig
        return dict(case=c,file=n,size=size,sha256=h.hexdigest(),upstream_digest=sig,type=mode,url=url)
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:files=list(pool.map(run,jobs))
    (kd/'selection.json').open('x').write(json.dumps(files,indent=2))
    (p/'protocol.json').open('x').write(json.dumps(dict(cases=cases),indent=2))
    (r/'renal_source_identity.json').open('x').write(json.dumps(dict(case_ids=cases,excluded_previously_seen_ids='00000-00099',selected_CT_sha256=new,screened_against_published_old_image_ois=len(prior),clinical_case_ids_unique_in_author_registry=True,case_registry_git_blob=official['dataset/kits23.json']['sha'],criteria_from_labels_only=True,public_identity_limit='Only deidentified author case key and content signatures are available, not a hospital patient/study reidentification table.'),indent=2))
    print('downloaded and verified',cases,flush=True)
if __name__=='__main__':main(*map(Path,sys.argv[1:]))

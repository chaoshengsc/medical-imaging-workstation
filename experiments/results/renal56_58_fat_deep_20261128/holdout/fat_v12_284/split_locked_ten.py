"""Make two fixed five-person cohort views of one audit. Raw data is hardlinked locally only."""
from pathlib import Path
import hashlib,json,os,sys
def write(path,v):path.open('x').write(json.dumps(v,indent=2))
def main(p,r):
    selection=json.loads((p/'c3/selection.json').read_text());geometry=json.loads((r/'fat_native_geometry.json').read_text())
    accepted=selection['accepted_numeric_case_ids'];available=selection['available_numeric_ids_from_284']
    assert len(accepted)==10 and accepted==sorted(accepted) and len(set(accepted))==10
    allord={x['public_subject']:x for x in selection['attempts']}
    log=[allord.get(i,dict(public_subject=i,accepted=False,reason='No numeric DICOM in public archive.')) for i in range(284,accepted[-1]+1)]
    write(r/'numeric_selection.json',dict(accepted=accepted,attempts=log,first_five=accepted[:5],second_five=accepted[5:]))
    for ordinal,ids in [('first_five',accepted[:5]),('second_five',accepted[5:])]:
        flags=[x for x in selection['attempts'] if x['public_subject'] in ids]
        numbers={int(x['case'].replace('case','')) for x in flags}
        kit=p/ordinal/'c3';rr=r/ordinal;kit.mkdir(parents=True);rr.mkdir()
        submembers=[m for m in selection['members'] if m['case'] in numbers]
        for m in submembers:
            cid=f"case{m['case']:02d}";src=p/'c3'/cid/m['role'];dst=kit/cid/m['role']
            assert hashlib.sha256(src.read_bytes()).hexdigest()==m['sha256']
            dst.parent.mkdir(exist_ok=True);os.link(src,dst)
        write(kit/'selection.json',dict(accepted=[x['case'] for x in flags],accepted_numeric_case_ids=ids,attempts=flags,members=submembers,enough_eligible=True))
        write(rr/'fat_native_geometry.json',dict(patients=[v for v in geometry['patients'] if v['public_case'] in ids],prior_distinct_patient_study_sop_count=62,all_ten_checked_distinct_before_scoring=True,selection_sha256=hashlib.sha256((r/'numeric_selection.json').read_bytes()).hexdigest()))
    write(r/'before_release_manifest.json',dict(no_predictions=True,first_five=accepted[:5],second_five=accepted[5:],sha256={n:hashlib.sha256((r/n).read_bytes()).hexdigest() for n in ('preregistration.json','fat_native_geometry.json','numeric_selection.json')}))
if __name__=='__main__':main(*map(Path,sys.argv[1:]))

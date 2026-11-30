"""Independent boundary controls and source-space residual checks on the released C3 cohort."""
import argparse
import json
from pathlib import Path
import numpy as np
from scipy import ndimage
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, CTImageStorage, generate_uid
from frozen_import import verified_import


def synthetic(api):
    from study_data import SeriesVolume
    sh=(96,96);truth=np.full(sh,42,np.int16)
    truth[2:94,2:94]=44
    # Deliberately distinct HU from the product's own test, non-square sampling.
    truth[21:27,21:38]=-520
    truth[27,21:38]=-264
    truth[28,21:38]=-108
    truth[46:54,46:54]=-108
    # Build narrow fat inside a mineralized ring with internal trabecular support.
    truth[66:77,16:29]=370
    truth[67:76,17:28]=166
    truth[69:72,21:25]=-106
    sm=generate_uid();study=generate_uid();frame=generate_uid()
    def make(plane,k,slope,intercept,pad=False):
        d=Dataset();d.file_meta=FileMetaDataset();d.file_meta.TransferSyntaxUID=ExplicitVRLittleEndian
        d.SOPClassUID=CTImageStorage;d.SOPInstanceUID=generate_uid();d.SeriesInstanceUID=sm;d.StudyInstanceUID=study
        d.FrameOfReferenceUID=frame;d.PatientID="SYNTHETIC-FOV";d.Modality="CT";d.RescaleType="HU";d.RescaleSlope=slope
        d.RescaleIntercept=intercept;d.ImagePositionPatient=[0,0,float(k)];d.InstanceNumber=k+1;d.Rows,d.Columns=plane.shape
        d.ImageOrientationPatient=[1,0,0,0,1,0];d.PixelSpacing=[.6,.5];d.SliceThickness=1.
        d.SamplesPerPixel=1;d.PhotometricInterpretation="MONOCHROME2";d.BitsAllocated=16
        d.BitsStored=16;d.HighBit=15;d.PixelRepresentation=1
        stored=((plane.astype(float)-intercept)/slope)
        assert np.array_equal(stored,stored.astype(np.int16))
        s=stored.astype('<i2')
        if pad:
            # One pixel at diagonally connected pocket border, encoded in *stored* units.
            s[20,20]=-1950;d.PixelPaddingValue=-1949;d.PixelPaddingRangeLimit=-1951
        d.PixelData=s.tobytes();return d
    inputs=[make(truth,0,1,-1000),make(truth,1,2,-1000),make(truth,2,2,-1000,True)]
    source=SeriesVolume.from_datasets(inputs)
    assert np.array_equal(source.volume[0],truth) and np.array_equal(source.volume[1],truth)
    assert [float(d.RescaleSlope) for d in source.datasets]==[1,2,2]
    assert not api._valid_hu_samples(source.volume[2],source.datasets[2])[20,20]
    full=api.fat_mask(source);soft=api.fat_mask(source,soft_tissue_only=True)
    assert np.all(full[:,28,21:38]) and not np.any(soft[:2,28,21:38]) and np.all(soft[2,28,21:38])
    assert np.array_equal(soft[0],soft[1]) and np.all(soft[:,46:54,46:54]) and np.all(full[:,69:72,21:25]) and not np.any(soft[:,69:72,21:25])
    mask=(truth>=-190)&(truth<=-30);valid=np.ones(sh,bool)
    def use(plane,v=valid,spacing=(.6,.5)):
        return api._exclude_internal_gas_rims(mask.copy(),plane.copy(),v.copy(),spacing)
    # Diagonal escape to the actual array boundary, with no edge-adjacent path under 4-neighbour connectivity.
    diag=truth.copy()
    for i in range(22):diag[i,i]=-280
    assert np.all(use(diag)[28,21:38])
    assert np.all(use(truth,spacing=(1.001,.5))[28,21:38])
    sharp=truth.copy();sharp[27,21:38]=-520
    assert np.all(use(sharp)[28,21:38])
    no_gas=truth.copy();no_gas[21:27,21:38]=-399
    assert np.all(use(no_gas)[28,21:38])
    return dict(equal_HU_after_different_per_slice_scales=True,reversed_stored_padding_range_respected=True,
                closed_unresolved_rim_removed_px_per_plane=17,diagonal_padding_and_border_retain_rim=True,
                preserved_isolated_fat_plateau_per_slice=64,closed_supported_marrow_omitted_voxels_per_slice=12,
                sharp_or_no_gas_guard=True,anisotropic_coarse_axis_guard=True)


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("cache",type=Path);ap.add_argument("report",type=Path);a=ap.parse_args()
    release=json.loads((a.report/"fat_release.json").read_text())
    api=verified_import(a.cache/"fat_candidate",release["packages"]["candidate"],"fat")
    tests=synthetic(api)
    from experiments.real_reference_validation.holdout.c3_pair import inspect_pair
    from experiments.results.real_reference_poles_deep_20261128.holdout.score_c3_deep import regions
    cohort=json.loads((a.cache/"c3/selection.json").read_text());reports=[]
    for sample in cohort["attempts"]:
        if not sample["accepted"]:continue
        n=sample["public_subject"];_,src,gt,tag,sp,e,te=inspect_pair(a.cache/"c3"/sample["case"])
        hu=src.volume[0];valid=api._valid_hu_samples(hu,src.datasets[0])
        rg=regions(hu,valid,sp);far=ndimage.distance_transform_edt(~gt,sampling=sp)>3.
        with np.load(a.cache/"fat_predictions_candidate"/(str(n)+".npz")) as ref:
            v=ref["soft"]
        with np.load(a.cache/"fat_predictions_baseline"/(str(n)+".npz")) as ref:
            old=ref["soft"]
        assert np.array_equal(api._exclude_internal_gas_rims(old,hu,valid,sp),v)
        fp=v & ~gt & rg["deep"] & far
        bone=valid & (hu>=250);ring=ndimage.binary_fill_holes(bone,structure=np.ones((3,3),bool)) & ~bone
        lower=valid & (hu<-400)
        gd=ndimage.distance_transform_edt(~lower,sampling=sp) if lower.any() else np.full(hu.shape,np.inf)
        bd=ndimage.distance_transform_edt(~bone,sampling=sp) if bone.any() else np.full(hu.shape,np.inf)
        labels,nc=ndimage.label(fp);sizes=np.bincount(labels.ravel())[1:]
        reports.append(dict(public_subject=n,residual_deep_over3mm=int(fp.sum()),within_2p5mm_HU_under_minus400=int((fp & (gd<=2.5)).sum()),
                            enclosed_by_ge250HU_wall=int((fp & ring).sum()),within_1mm_ge250HU=int((fp & (bd<=1)).sum()),
                            on_released_manual_muscle=int((fp & (tag==1)).sum()),components_4c=int(nc),largest_component_pixels=int(max(sizes,default=0))))
    with (a.report/"v8_independent_product_audit.json").open("x") as f:
        json.dump(dict(synthetic=tests,per_subject_remaining=reports,interpretation="Geometric proxies overlap and are not anatomical tissue labels. TAG labels only class 5 fat, class 1 muscle, remainder outside these annotations. No adjudicated air-pocket, vessel, marrow or tumor annotation on this set."),f,indent=2)


if __name__=="__main__":main()

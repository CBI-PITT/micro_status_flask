"""Queue only the deconvolution stage of the MesoSPIM automated pipeline."""

import argparse
import sys
from pathlib import Path

import settings


def main():
    parser = argparse.ArgumentParser(description='Queue MesoSPIM deconvolution only')
    parser.add_argument('dir_loc', type=Path)
    args = parser.parse_args()

    mesospim_package_dir = Path(settings.MESOSPIM_PROCESSING_SCRIPT).parent
    sys.path.insert(0, str(mesospim_package_dir))

    from automated import (
        convert_btf_tiles_to_omezarr_slurm_array,
        find_omezarr_tile_collection,
        get_omezarr_output_directory_for_btf_conversion,
        queue_bigstitcher_xml,
    )
    from bigstitcher import (
        does_dir_contain_bigstitcher_metadata,
        get_ome_zarr_directory_from_xml,
        mesospim_metadata_to_bigstitcher_xml,
    )
    from metadata import collect_all_metadata, get_first_entry
    from rl import validate_metadata_objective_parameters
    from slurm import decon_dir
    from utils import ensure_path

    dir_loc = ensure_path(args.dir_loc)
    metadata_by_channel = collect_all_metadata(dir_loc)
    first_metadata_entry = get_first_entry(metadata_by_channel)
    validate_metadata_objective_parameters(first_metadata_entry)

    refractive_index = first_metadata_entry.get('refractive_index')
    if not refractive_index:
        raise RuntimeError(
            f'No refractive index found in metadata for {dir_loc}; decon was not queued.')

    file_type = None
    omezarr_xml = does_dir_contain_bigstitcher_metadata(dir_loc)
    omezarr_path = get_ome_zarr_directory_from_xml(omezarr_xml)
    if omezarr_path:
        dir_loc = omezarr_path
        file_type = '.ome.zarr'
    else:
        btf_present = len(tuple(dir_loc.glob('*.btf'))) > 0
        omezarr_collection = find_omezarr_tile_collection(dir_loc)
        if btf_present:
            file_type = '.btf'
        elif omezarr_collection:
            dir_loc = omezarr_collection
            file_type = '.ome.zarr'
        else:
            raise FileNotFoundError(
                f"Supported file types [.ome.zarr, .btf] were not found: '{dir_loc}'")

    if file_type == '.ome.zarr':
        xml_path = Path(dir_loc.as_posix() + '.xml')
        if not xml_path.exists():
            mesospim_metadata_to_bigstitcher_xml(
                output_xml_path=xml_path,
                different_relative_zarr_path=dir_loc.name,
                modify_filename_in_xml='.ome.zarr',
            )

    job_number = None
    out_dir = dir_loc
    decon_ram_estimate_dir = out_dir
    if file_type == '.btf':
        decon_ram_estimate_dir = dir_loc
        out_dir = get_omezarr_output_directory_for_btf_conversion(
            dir_loc, file_type=file_type)
        job_number = convert_btf_tiles_to_omezarr_slurm_array(
            dir_loc,
            file_type=file_type,
            queue_alignment=False,
            final_file_type='omezarr',
            after_slurm_jobs=None,
            supernice=False,
            make_xml=False,
            ims_resolution_level=0,
        )
        file_type = '.ome.zarr'

    job_number = queue_bigstitcher_xml(
        dir_loc, out_dir, after_job_number=job_number, supernice=False)
    job_number, out_dir = decon_dir(
        out_dir,
        refractive_index,
        objective=None,
        file_type=file_type,
        out_file_type='.ome.zarr',
        iterations=20,
        frames_per_chunk=None,
        num_parallel=None,
        after_slurm_jobs=[job_number] if job_number else None,
        ram_estimate_dir=decon_ram_estimate_dir,
    )
    if job_number:
        print(f'Decon rerun submitted as SLURM job {job_number}. Output: {out_dir}')
    else:
        print(f'No decon tiles needed to be queued. Output: {out_dir}')


if __name__ == '__main__':
    main()

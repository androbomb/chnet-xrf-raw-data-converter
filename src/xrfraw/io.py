"""Write Dataset to NPZ/HDF5 (M3) + core conversion pipeline (M5).

No silent overwrite (FileExistsError), atomic write via temp file + rename.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path

import h5py
import numpy as np

from .dataset import Dataset
from .data import read_raw
from .processing import rebin, rebin_to as rebin_to_depth, with_calibration


def _arrays(ds: Dataset) -> dict:
    a = {"img": ds.img, "channel": ds.channel,
         "x_axis": ds.x_axis, "y_axis": ds.y_axis, "mask": ds.mask}
    if ds.energy is not None:
        a["energy_axis"] = ds.energy
    return a


def _attrs(ds: Dataset, compress: int) -> dict:
    """Scalar fields for the HDF5 root attrs / NPZ 'attrs' JSON (output_schema)."""
    meta = ds.metadata
    attrs = {
        "format": meta["format"],
        "source_file": meta["source_file"],
        "n_channels": meta["n_channels"],
        "dtype": meta["dtype"],
        "n_events": meta["n_events"],
        "metadata_json": json.dumps(meta, ensure_ascii=False),
        "software": meta["software"],
        "created_utc": meta["created_utc"],
    }
    attrs["compression"] = compress
    cal = meta.get("calibration")
    if cal:
        # effective (post-rebin) m/q; original kept distinct. File 0.1.1
        # hanno m/q gia' efficaci e niente m_rebinned/rebin_factor.
        attrs["calibration_m"] = cal.get("m_rebinned", cal["m"])
        attrs["calibration_q"] = cal.get("q_rebinned", cal["q"])
        attrs["calibration_m_original"] = cal["m"]
        attrs["calibration_q_original"] = cal["q"]
        attrs["rebin_factor"] = cal.get("rebin_factor", 1)
        attrs["energy_unit"] = cal.get("energy_unit", "keV")
        attrs["bin_convention"] = cal.get("convention", "bin-mean")
    return attrs


def _write_path(path, overwrite):
    path = Path(path)
    if path.exists() and not overwrite:
        raise FileExistsError(f"output already exists: {path} (use overwrite=True)")
    return path


def _validate_compress(compress):
    if not isinstance(compress, int) or isinstance(compress, bool) or not 0 <= compress <= 9:
        raise ValueError(f"compress must be an int 0..9 (0 = none), got {compress!r}")


def write_h5(ds: Dataset, path, compress: int = 4,
             overwrite: bool = False) -> Path:
    """Write Dataset to HDF5, atomically; refuse overwrite by default."""
    path = _write_path(path, overwrite)
    _validate_compress(compress)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".part", dir=path.parent)
    os.close(fd)
    try:
        kw = {} if compress == 0 else {"compression": "gzip", "compression_opts": compress}
        with h5py.File(tmp, "w") as f:
            for k, v in _arrays(ds).items():
                f.create_dataset(k, data=v, **kw)
            f.attrs.update(_attrs(ds, compress))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def write_npz(ds: Dataset, path, compress: int = 4,
              overwrite: bool = False) -> Path:
    """Write Dataset to NPZ, atomically; refuse overwrite by default."""
    path = _write_path(path, overwrite)
    _validate_compress(compress)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".part", dir=path.parent)
    os.close(fd)
    try:
        a = _arrays(ds)
        a["attrs"] = np.array(json.dumps(_attrs(ds, compress), ensure_ascii=False))
        if compress == 0:
            np.savez(tmp, **a)
        else:
            np.savez_compressed(tmp, **a, compresslevel=compress)
        os.replace(tmp + ".npz", path)
    except BaseException:
        for p in (tmp, tmp + ".npz"):
            with contextlib.suppress(OSError):
                os.unlink(p)
        raise
    return path


def read_npz(path) -> Dataset:
    """Read an NPZ Dataset written by xrfraw."""
    with np.load(path) as z:
        missing = [k for k in ("img", "channel", "x_axis", "y_axis", "mask") if k not in z.files]
        if missing:
            raise ValueError(f"NPZ missing required key(s): {', '.join(missing)}")
        attrs = json.loads(z["attrs"].item())
        meta = json.loads(attrs["metadata_json"])
        img, channel = z["img"], z["channel"]
        x_axis, y_axis, mask = z["x_axis"], z["y_axis"], z["mask"]
        energy = z["energy_axis"] if "energy_axis" in z.files else None
    cal = meta.get("calibration")
    cal_m = cal.get("m_rebinned", cal["m"]) if cal else None
    cal_q = cal.get("q_rebinned", cal["q"]) if cal else None
    return Dataset(img=img, channel=channel, x_axis=x_axis, y_axis=y_axis,
                   mask=mask, metadata=meta, source_file=attrs["source_file"],
                   n_events=attrs["n_events"], energy=energy,
                   calibration_m=cal_m, calibration_q=cal_q, calibrated=bool(cal))


def read_h5(path) -> Dataset:
    """Read an HDF5 Dataset written by xrfraw."""
    with h5py.File(path, "r") as f:
        missing = [k for k in ("img", "channel", "x_axis", "y_axis", "mask") if k not in f]
        if missing:
            raise ValueError(f"HDF5 missing required key(s): {', '.join(missing)}")
        attrs = dict(f.attrs)
        meta = json.loads(attrs["metadata_json"])
        img, channel = f["img"][()], f["channel"][()]
        x_axis, y_axis, mask = f["x_axis"][()], f["y_axis"][()], f["mask"][()]
        energy = f["energy_axis"][()] if "energy_axis" in f else None
    cal = meta.get("calibration")
    cal_m = cal.get("m_rebinned", cal["m"]) if cal else None
    cal_q = cal.get("q_rebinned", cal["q"]) if cal else None
    return Dataset(img=img, channel=channel, x_axis=x_axis, y_axis=y_axis,
                   mask=mask, metadata=meta, source_file=attrs["source_file"],
                   n_events=int(attrs["n_events"]), energy=energy,
                   calibration_m=cal_m, calibration_q=cal_q, calibrated=bool(cal))


def read_infer_type(path) -> Dataset:
    """Read a supported xrfraw file, dispatching by its extension."""
    path = Path(path)
    name = path.name.lower()
    if name.endswith(".npz"):
        return read_npz(path)
    if path.suffix.lower() in (".h5", ".hdf5"):
        return read_h5(path)
    if name.endswith((".ome.tif", ".ome.tiff")):
        from .ome import read_ome
        return read_ome(path)
    if path.suffix.lower() == ".fits":
        from .fits import read_fits
        return read_fits(path)
    raise ValueError(f"unsupported file extension: {path.suffix or path.name!r}")


def write_dataset(ds: Dataset, path, fmt: str = "h5", compress: int = 4,
                  overwrite: bool = False) -> Path:
    """Write ``ds`` to ``path`` as .h5, .npz or .ome.tif (atomic, no silent overwrite).

    compress: level 0..9 (0 = uncompressed; default 4) — gzip for h5/npz,
    zlib for ome.
    """
    path = Path(path)
    if path.exists() and not overwrite:
        raise FileExistsError(f"output already exists: {path} (use overwrite=True)")
    fmt = fmt.lower()
    if fmt not in ("h5", "npz", "ome", "fits"):
        raise ValueError(f"fmt must be 'h5', 'npz', 'ome' or 'fits', got {fmt!r}")
    if not isinstance(compress, int) or isinstance(compress, bool) or not 0 <= compress <= 9:
        raise ValueError(f"compress must be an int 0..9 (0 = none), got {compress!r}")
    if fmt == "h5":
        return write_h5(ds, path, compress, overwrite)
    if fmt == "npz":
        return write_npz(ds, path, compress, overwrite)

    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".part", dir=path.parent)
    os.close(fd)
    try:
        if fmt == "ome":
            from . import ome
            ome.write_ome(ds, tmp, compress=compress)
            os.replace(tmp, path)
        elif fmt == "fits":
            from . import fits as fits_mod
            fits_mod.write_fits(ds, tmp)
            os.replace(tmp, path)
    except BaseException:
        for p in (tmp, tmp + ".npz"):
            with contextlib.suppress(OSError):
                os.unlink(p)
        raise
    return path


def convert_file(src, out_path, *, fmt: str = "h5", n_channels: int | None = None,
                 dtype: str = "uint32", metadata=None, rebin_spec=None,
                 rebin_to=None, cal=None, compress: int = 4,
                 overwrite: bool = False) -> Dataset:
    """Core pipeline (shared CLI/UI, M5): read_raw -> with_calibration ->
    optional rebin -> write_dataset. Returns the written Dataset.

    n_channels: exact output depth (h, w, n_channels); default 16384.
    cal: None -> apply the dataset's known_calibration when present;
         dict(m=, q=, provenance=) -> apply that one explicitly.
    rebin_spec: None or (size, "sum" | "mean") — factor-based rebin.
    rebin_to: None or a target depth in (512, 1024, 2048, 4096, 8192) —
        (h, w, N) -> (h, w, rebin_to), sum-only, totals preserved;
        mutually exclusive with rebin_spec.
    compress: gzip level 0..9 for the output file (0 = none; default 4).
    """
    if rebin_spec and rebin_to is not None:
        raise ValueError("pass either rebin_spec or rebin_to, not both")
    kwargs = {"dtype": dtype}
    if n_channels:
        kwargs["n_channels"] = n_channels
    if metadata:
        kwargs["metadata"] = metadata
    ds = read_raw(src, **kwargs)
    c = cal if cal is not None else ds.metadata.get("known_calibration")
    if c:
        ds = with_calibration(ds, c["m"], c["q"],
                              provenance=c.get("provenance", "external"))
    if rebin_spec:
        ds = rebin(ds, rebin_spec[0], how=rebin_spec[1])
    elif rebin_to is not None:
        ds = rebin_to_depth(ds, rebin_to)
    write_dataset(ds, out_path, fmt=fmt, compress=compress, overwrite=overwrite)
    return ds

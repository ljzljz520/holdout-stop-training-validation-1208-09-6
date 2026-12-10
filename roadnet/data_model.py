"""Binary dataset layout and in-memory representation.

Files (all little-endian):
  stations.bin   int32 sid, double lon, double lat (20 bytes/row)
  edges.bin      int32 eid, int32 src, int32 dst (12 bytes/row)
  features.bin   4 * float64 per edge
  labels.bin     1 * float64 per edge
  trips.json     [{id, edges:[eid...], stations:[sid...], blind: bool}]
  holdout.json   [trip_id, ...]  (fixed 5000 entities for the bundled sample)
  blind.json     {"station_ids": [...]}
  meta.json      {"n_stations", "n_edges", ...}
"""
from __future__ import annotations

import array
import json
import os
import struct
from dataclasses import dataclass

import roadnet.config as cfg


def _read_native(path: str, typecode: str) -> array.array:
    """Read a little-endian binary file regardless of host endianness."""
    a = array.array(typecode)
    with open(path, "rb") as fh:
        a.fromfile(fh, os.path.getsize(path) // a.itemsize)
    if a.itemsize > 1 and struct.unpack("<H", b"\x01\x00")[0] != 1:
        a.byteswap()
    return a


@dataclass
class Dataset:
    n_stations: int
    n_edges: int
    station_ids: array.array      # int32
    lon: array.array             # float64
    lat: array.array             # float64
    edge_ids: array.array        # int32
    edge_src: array.array        # int32
    edge_dst: array.array        # int32
    X: array.array               # float64, 4 * n_edges
    y: array.array               # float64, n_edges
    trips: list
    holdout_ids: list
    blind_stations: list
    meta: dict
    _incident: list | None = None

    @classmethod
    def load(cls, root: str = cfg.DATA_DIR) -> "Dataset":
        n = os.path.getsize(os.path.join(root, "stations.bin")) // 20
        sids = array.array("i")
        lon = array.array("d")
        lat = array.array("d")
        with open(os.path.join(root, "stations.bin"), "rb") as fh:
            for _ in range(n):
                sid, lo, la = struct.unpack("<Idd", fh.read(20))
                sids.append(sid)
                lon.append(lo)
                lat.append(la)
        edges = _read_native(os.path.join(root, "edges.bin"), "i")
        eids = edges[0::3]
        src = edges[1::3]
        dst = edges[2::3]
        X = _read_native(os.path.join(root, "features.bin"), "d")
        y = _read_native(os.path.join(root, "labels.bin"), "d")
        with open(os.path.join(root, "trips.json"), encoding="utf-8") as fh:
            trips = json.load(fh)
        with open(os.path.join(root, "sample_config", "holdout.json"), encoding="utf-8") as fh:
            holdout = json.load(fh)
        with open(os.path.join(root, "sample_config", "blind.json"), encoding="utf-8") as fh:
            blind = json.load(fh)["station_ids"]
        with open(os.path.join(root, "meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        return cls(
            n_stations=len(sids), n_edges=len(eids),
            station_ids=sids, lon=lon, lat=lat,
            edge_ids=eids, edge_src=src, edge_dst=dst,
            X=X, y=y, trips=trips, holdout_ids=holdout,
            blind_stations=list(blind), meta=meta,
        )

    def incident_edges(self) -> list:
        """station_id -> list of edge row indices (built lazily, cached)."""
        if self._incident is None:
            inc = [[] for _ in range(self.n_stations)]
            src, dst = self.edge_src, self.edge_dst
            for e in range(self.n_edges):
                inc[src[e]].append(e)
                inc[dst[e]].append(e)
            self._incident = inc
        return self._incident

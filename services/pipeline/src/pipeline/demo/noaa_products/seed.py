"""`python -m pipeline.demo.noaa_products.seed seed | status | stop`

Builds the NOAA product worked examples on a local stack, against LIVE NODD
buckets. Needs `goes-seed` run first (it reuses the anonymous `goes-nodd`
connection and the runtime images) and CREDENTIALS_MASTER_KEY in the
environment (the NOAA-21 connection stores a sealed empty envelope).

`stop` disables the three ingest associations; nothing is deleted. Left
running, the examples store roughly 0.6 GB an hour (see README.md).
"""

from __future__ import annotations

import json
import os
import sys

import psycopg

from pipeline.connections.envelope import load_master_key, seal
from pipeline.demo.goes import extractor_code
from pipeline.demo.noaa_products import code
from pipeline.demo.platform import (
    enable_serving,
    install_process,
    put_collection,
    request,
    say,
    upsert_association,
    upsert_connection,
)

DATABASE_URL = os.environ.get(
    "NOAA_DEMO_DATABASE_URL", "postgresql://username:password@localhost:5433/postgis"
)
STAC_URL = os.environ.get("NOAA_DEMO_STAC_URL", "http://localhost:8082")
GROUP, CREATED_BY = "earth-observation", "noaa-products-demo"

L1B, FIRE = "goes19-abi-l1b-radc", "goes19-fire"
LCFA, GLM_GRID, GLM_5MIN = "goes19-glm-lcfa", "goes19-glm-grid", "goes19-glm-5min"
GLM_1MIN = "goes19-glm-1min"
EFIRE, VIIRS_POINTS = "n21-viirs-efire", "n21-viirs-fire-points"
COLLECTIONS = (L1B, FIRE, LCFA, GLM_GRID, GLM_1MIN, GLM_5MIN, EFIRE, VIIRS_POINTS)

_ID = "57a70000-0000-4000-8000-0000000000{:02x}"
#: name -> (process id, revision id)
IDS = {
    name: (_ID.format(2 * n + 1), _ID.format(2 * n + 2))
    for n, name in enumerate(
        (
            "l1b_extractor",
            "fire",
            "glm_extractor",
            "glm_grid",
            "viirs_extractor",
            "viirs_points",
            "glm_5min",
            "glm_1min",
        )
    )
}
TRIGGER = {"kind": "item_event", "item_filter": None}
CONUS = [-152.0, 14.0, -52.0, 57.0]
GLM_DISK = [-141.2, -54.0, -9.2, 54.0]
WORLD = [-180.0, -90.0, 180.0, 90.0]


def runtime(memory_mb: int, timeout_seconds: int, image: str = "stactools") -> dict:
    return {
        "kind": "inline_python",
        "image": None,
        "runtime_image": image,
        "hardware": {"profile": "standard", "cpu": 1, "gpu_count": 0},
        "memory_mb": memory_mb,
        "timeout_seconds": timeout_seconds,
        "retry": {"max_attempts": 2, "backoff": "exponential"},
        "network": {"level": "isolated", "hosts": []},
    }


def collection_document(collection_id: str, description: str, bbox: list[float]) -> dict:
    return {
        "type": "Collection",
        "stac_version": "1.0.0",
        "id": collection_id,
        "description": description,
        "license": "proprietary",
        "extent": {
            "spatial": {"bbox": [bbox]},
            "temporal": {"interval": [["2026-12-18T00:00:00Z", None]]},
        },
        "links": [],
    }


def ingest_config(
    source_path: str,
    *,
    storage_mode: str,
    extractor_id: str,
    window: str,
    max_files: int,
    include: tuple[str, ...] = (),
    path_template: str = "{Y}/{j}/{H}/",
) -> dict:
    return {
        "source_path": source_path,
        "include": list(include),
        "exclude": [],
        "poll_frequency_seconds": 60,
        "storage_mode": storage_mode,
        "path_template": path_template,
        "window": {"begin": window, "end": None},
        "max_files_per_poll": max_files,
        "grouping": {"rule": "none", "timeout_seconds": 900, "on_timeout": "ingest_partial"},
        "metadata": {"strategy": "extractor", "extractor": {"process_id": extractor_id}},
        "post_ingest": "leave",
    }


def l1b_extractor_code() -> str:
    """The GOES demo's extractor, taught that an L1b file's grid is `Rad`."""
    old = 'band = "CMI_C02" if "CMI_C02" in names else "CMI"'
    new = 'band = "CMI_C02" if "CMI_C02" in names else ("Rad" if "Rad" in names else "CMI")'
    source = extractor_code()
    if old not in source:
        raise SystemExit("pipeline.demo.goes.extractor changed: update l1b_extractor_code()")
    return source.replace(old, new)


COLLECTION_DOCUMENTS = (
    (L1B, "GOES-19 ABI L1b CONUS radiances, bands C06/C07/C14/C15, copied from NODD.", CONUS),
    (FIRE, "Active-fire mask (COG) and fire pixels (GeoParquet) derived from ABI L1b.", CONUS),
    (LCFA, "GOES-19 GLM L2 LCFA flashes, copied from NODD.", GLM_DISK),
    (GLM_GRID, "Gridded GLM lightning (COG) and flashes (GeoParquet) per 20 s file.", GLM_DISK),
    (GLM_1MIN, "1-minute gridded GLM lightning (COG), a fan-in of 3 LCFA files.", GLM_DISK),
    (GLM_5MIN, "5-minute gridded GLM lightning (COG), a fan-in of 15 LCFA files.", GLM_DISK),
    (EFIRE, "NOAA-21 VIIRS I-band active-fire EDR granules, catalogued in place.", WORLD),
    (VIIRS_POINTS, "VIIRS 375 m fire pixels as GeoParquet, one item per granule.", WORLD),
)

#: (key, name, kind, description, runtime, code, sources, outputs)
PROCESSES = (
    ("l1b_extractor", "noaa-abi-l1b-metadata", "extractor",
     "Dates and footprints ABI L1b band files.", runtime(1024, 120, "default"), None, (), ()),
    ("glm_extractor", "noaa-glm-metadata", "extractor",
     "Dates and footprints GLM LCFA files.", runtime(512, 120, "default"),
     ("glm_extractor.py", {}), (), ()),
    ("viirs_extractor", "noaa-viirs-efire-metadata", "extractor",
     "Dates and footprints VIIRS fire EDR granules.", runtime(1024, 120),
     ("viirs_extractor.py", {}), (), ()),
    ("fire", "noaa-goes-fire", "transform",
     "Fire detections from ABI L1b; finds sibling bands and the previous scan by S3 key.",
     runtime(3072, 600), ("fire.py", {"output_collection": FIRE}), (L1B,), (FIRE,)),
    ("glm_grid", "noaa-glm-grid", "transform",
     "Gridded lightning (FED/TOE/MFA) and flash points per GLM LCFA file.",
     runtime(4096, 600), ("glm_grid.py", {"output_collection": GLM_GRID, "mode": "file"}),
     (LCFA,), (GLM_GRID,)),
    ("glm_1min", "noaa-glm-1min", "transform",
     "1-minute gridded lightning; finds the window's 3 LCFA files by S3 key.",
     runtime(4096, 600), ("glm_grid.py", {"output_collection": GLM_1MIN, "mode": "1min"}),
     (LCFA,), (GLM_1MIN,)),
    ("glm_5min", "noaa-glm-5min", "transform",
     "5-minute gridded lightning; finds the window's 15 LCFA files by S3 key.",
     runtime(4096, 600), ("glm_grid.py", {"output_collection": GLM_5MIN, "mode": "5min"}),
     (LCFA,), (GLM_5MIN,)),
    ("viirs_points", "noaa-viirs-fire-points", "transform",
     "VIIRS fire EDR -> GeoParquet fire pixels.", runtime(1024, 300),
     ("viirs_fire.py", {"output_collection": VIIRS_POINTS}), (EFIRE,), (VIIRS_POINTS,)),
)  # fmt: skip


def seed() -> int:
    master_key = load_master_key(dict(os.environ))
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        row = conn.execute(
            "SELECT id FROM stac_higher.connections WHERE name = 'goes-nodd' AND deleted_at IS NULL"
        ).fetchone()
        if not row:
            raise SystemExit("no goes-nodd connection: run `python -m pipeline.demo goes-seed`")
        goes = row[0]

        for collection_id, description, bbox in COLLECTION_DOCUMENTS:
            put_collection(STAC_URL, collection_document(collection_id, description, bbox))
            enable_serving(conn, collection_id, GROUP)

        for key, name, kind, description, runtime_doc, script, sources, outputs in PROCESSES:
            install_process(
                conn,
                process_id=IDS[key][0],
                revision_id=IDS[key][1],
                name=name,
                description=f"NOAA products worked example: {description}",
                group=GROUP,
                created_by=CREATED_BY,
                kind=kind,
                max_runs_per_hour=600,
                runtime=runtime_doc,
                code=l1b_extractor_code() if script is None else code(script[0], **script[1]),
                sources=tuple((source, TRIGGER) for source in sources),
                outputs=outputs,
            )
            say(f"  process {name} deployed ({kind})")

        n21 = upsert_connection(
            conn,
            name="jpss-n21-nodd",
            protocol="s3",
            config={"bucket": "noaa-nesdis-n21-pds", "region": "us-east-1", "anonymous": True},
            credentials=seal("{}", master_key),
            group=GROUP,
            created_by=CREATED_BY,
        )
        associations = (
            # COPY mode: the fire process lists this collection's canonical
            # prefix to find a scan's other bands and the previous scan.
            (L1B, goes, ingest_config(
                "ABI-L1b-RadC/", storage_mode="copy", extractor_id=IDS["l1b_extractor"][0],
                window="-1h", max_files=12,
                include=("**/*C06_G19*", "**/*C07_G19*", "**/*C14_G19*", "**/*C15_G19*"))),
            # COPY mode for the same reason: the 5-minute fan-in.
            (LCFA, goes, ingest_config(
                "GLM-L2-LCFA/", storage_mode="copy", extractor_id=IDS["glm_extractor"][0],
                window="-15m", max_files=6)),
            (EFIRE, n21, ingest_config(
                "VIIRS_EFIRE_VIIRSI_EDR/", storage_mode="reference",
                extractor_id=IDS["viirs_extractor"][0], window="-3h", max_files=20,
                path_template="{Y}/{m}/{d}/")),
        )  # fmt: skip
        for collection_id, connection_id, config in associations:
            association = upsert_association(
                conn,
                collection_id=collection_id,
                connection_id=connection_id,
                direction="ingest",
                config=config,
                created_by=CREATED_BY,
            )
            say(f"  ingest association {association} -> {collection_id}")
    say("")
    say(
        "Polls run on the pipeline's minute tick: `... seed status`, and `... seed stop` when done."
    )
    return 0


def status() -> int:
    with psycopg.connect(DATABASE_URL) as conn:
        runs = conn.execute(
            "SELECT p.name, r.status, count(*), max(coalesce(r.error, ''))"
            "  FROM stac_higher.process_runs r"
            "  JOIN stac_higher.processes p ON p.id = r.process_id"
            " WHERE p.created_by = %s GROUP BY 1, 2 ORDER BY 1, 2",
            (CREATED_BY,),
        ).fetchall()
        ledger = conn.execute(
            "SELECT cc.collection_id, f.status, count(*)"
            "  FROM stac_higher.ingest_files f"
            "  JOIN stac_higher.collection_connections cc ON cc.id = f.association_id"
            " WHERE cc.created_by = %s GROUP BY 1, 2 ORDER BY 1, 2",
            (CREATED_BY,),
        ).fetchall()
    for name, state, count, error in runs:
        say(f"  {name:<28} {state:<12} {count:>5}  {error[:80]}")
    for collection_id, state, count in ledger:
        say(f"  ledger {collection_id:<24} {state:<10} {count}")
    for collection_id in COLLECTIONS:
        status_code, body = request(f"{STAC_URL}/collections/{collection_id}/items?limit=100")
        count = len(json.loads(body).get("features", [])) if status_code == 200 else status_code
        say(f"  {collection_id}: {count} item(s) (first page)")
    return 0


def stop() -> int:
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        disabled = conn.execute(
            "UPDATE stac_higher.collection_connections SET enabled = false"
            " WHERE created_by = %s AND direction = 'ingest'",
            (CREATED_BY,),
        ).rowcount
    say(f"disabled {disabled} ingest association(s)")
    return 0


COMMANDS = {"seed": seed, "status": status, "stop": stop}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise SystemExit(f"usage: python -m pipeline.demo.noaa_products.seed {'|'.join(COMMANDS)}")
    raise SystemExit(COMMANDS[sys.argv[1]]())

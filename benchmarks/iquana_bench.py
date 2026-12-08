#!/usr/bin/env python3
"""Runtime benchmark for an IQUANA deployment.

Measures how long the main functions take on the machine that hosts IQUANA:

* ``prompt``     prompt-to-outline time of the AI service (point or box prompt)
* ``embed``      whole-image embedding time of the AI service
* ``batch-job``  per-image time of a finished batch inference job, read back from the
                 timings the backend already records for every work item
* ``queue``      time to build the annotation queue for each ordering method
* ``clicks``     simulated clicking against reference masks: clicks needed to reach a
                 target overlap, and the response time of every click
* ``instances``  automatic instance models (e.g. the polyp models) on every image of a
                 COCO file: precision, recall and F1 against the reference outlines
* ``hardware``   GPU, CPU and memory of the host, for the results table
* ``report``     median, 95th percentile and run count per function and model, plus the
                 click-simulation summary and the estimated annotation time per object

Every measuring command appends one JSON record per run to ``<out>/runs.jsonl``, so
several commands (and several sessions) can feed one report.

All commands except ``clicks`` use only the Python standard library, so they run on the
server without installing anything. ``clicks`` needs NumPy and OpenCV to read masks and
place clicks; run it inside the AI service environment, which already has both. The
script must run on the host itself: the AI service accepts local connections only, and
it reads images from the file paths it is given.

Secrets: the backend token is read from the ``IQUANA_TOKEN`` environment variable or
obtained by logging in with a password typed at a hidden prompt. Neither is printed or
written to disk.
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_AI_URL = "http://localhost:8004"
DEFAULT_BACKEND_URL = "http://localhost:8000"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}
# Generous timeout: a cold model load from MLflow can take minutes on first use.
REQUEST_TIMEOUT_S = 600


# --------------------------------------------------------------------------- HTTP

class RequestFailed(RuntimeError):
    """An HTTP call returned an error status or could not be made."""


def http_json(method: str, url: str, *, body: dict | None = None, form: dict | None = None,
              token: str | None = None) -> tuple[dict | list, float]:
    """Send one request and return the decoded JSON body and the wall-clock seconds.

    Timing covers the full round trip (send, server work, receive), which is what a
    client of the service experiences. JSON decoding happens after the clock stops.
    """
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        # Keep the server's message short; it never contains the token we sent.
        detail = exc.read()[:300].decode(errors="replace")
        raise RequestFailed(f"{method} {url} -> HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise RequestFailed(f"{method} {url} -> {exc}") from None
    elapsed = time.perf_counter() - started
    return (json.loads(raw) if raw else {}), elapsed


def backend_token(args: argparse.Namespace) -> str:
    """Return a backend access token without ever echoing it."""
    token = os.environ.get("IQUANA_TOKEN")
    if token:
        return token
    if not args.username:
        sys.exit("Set IQUANA_TOKEN or pass --username to log in.")
    password = getpass.getpass(f"Password for {args.username}: ")
    reply, _ = http_json("POST", f"{args.backend_url}/auth/login",
                         form={"username": args.username, "password": password})
    return reply["access_token"]


# ----------------------------------------------------------------------- records

def append_record(out_dir: Path, record: dict) -> None:
    """Append one run to the shared results file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    record.setdefault("recorded_at", dt.datetime.now(dt.timezone.utc).isoformat())
    with open(out_dir / "runs.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def collect_images(paths: list[str], limit: int) -> list[str]:
    """Expand files and folders into a sorted list of image paths."""
    images: list[str] = []
    for entry in paths:
        path = Path(entry)
        if path.is_dir():
            images += sorted(str(p) for p in path.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
        elif path.is_file():
            images.append(str(path))
        else:
            sys.exit(f"Not found: {entry}")
    if not images:
        sys.exit("No images found.")
    return images[:limit] if limit else images


# ---------------------------------------------------------------- AI service runs

def prompt_body(image: str, model: str, prompt: str) -> dict:
    """One prompted-segmentation request with a fixed, image-centred prompt.

    A fixed prompt keeps runs comparable: the benchmark measures speed, not outline
    quality, so where the object lies does not matter.
    """
    if prompt == "box":
        prompts = {"box_prompt": {"min_x": 0.25, "min_y": 0.25, "max_x": 0.75, "max_y": 0.75}}
    else:
        prompts = {"point_prompts": [{"x": 0.5, "y": 0.5, "label": True}]}
    return {"image_url": image, "user_id": "benchmark", "model_registry_key": model,
            "prompts": prompts}


def embed_body(image: str, model: str) -> dict:
    """One whole-image embedding request, as the backend sends when preparing a dataset."""
    return {"image_url": image, "user_id": "benchmark", "model_registry_key": model,
            "image_kinds": ["image_cls"]}


def run_ai_benchmark(args: argparse.Namespace, function: str, path: str, build_body) -> None:
    """Time repeated AI-service calls for each model.

    The first call per model is labelled ``first``. If the AI service was restarted just
    before, it includes loading the model from MLflow (a cold start). Later calls are
    labelled ``warm``; ``--warmup`` calls are made but not recorded.
    """
    images = collect_images(args.images, args.max_images)
    out_dir = Path(args.out)
    for model in args.models:
        url = f"{args.ai_url}{path}"
        # One "first" call, then the unrecorded warm-up calls, then --runs recorded calls.
        for index in range(1 + args.warmup + args.runs):
            image = images[index % len(images)]
            phase = "first" if index == 0 else "warm"
            record = {"function": function, "model": model, "phase": phase,
                      "image": os.path.basename(image)}
            if function == "prompt":
                record["prompt"] = args.prompt
            try:
                reply, seconds = http_json("POST", url, body=build_body(image, model))
                record.update(ok=True, seconds=seconds, results=len(reply.get("result") or []))
            except RequestFailed as exc:
                record.update(ok=False, error=str(exc))
            if 1 <= index <= args.warmup:
                continue  # warm-up runs settle caches and are not reported
            append_record(out_dir, record)
            status = f"{record['seconds']:.3f}s" if record["ok"] else record["error"]
            print(f"{function} {model} #{index} [{phase}] {status}")


def cmd_prompt(args: argparse.Namespace) -> None:
    run_ai_benchmark(args, "prompt", "/prompted-segmentation/inference",
                     lambda image, model: prompt_body(image, model, args.prompt))


def cmd_embed(args: argparse.Namespace) -> None:
    run_ai_benchmark(args, "embed", "/embed/inference", embed_body)


def cmd_models(args: argparse.Namespace) -> None:
    """List the models each benchmarked AI-service task can serve right now."""
    for task in ("prompted-segmentation", "embed", "instance-segmentation"):
        try:
            reply, _ = http_json("GET", f"{args.ai_url}/{task}/models/all/available")
        except RequestFailed as exc:
            print(f"{task}: {exc}")
            continue
        keys = [m.get("registry_key") or m.get("name") or str(m) for m in reply.get("result", [])]
        print(f"{task}: {', '.join(keys) or '(none ready)'}")


# -------------------------------------------------------------- click simulation

def load_array_libs():
    """Import NumPy and OpenCV only for ``clicks``, so the other commands stay stdlib-only."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        sys.exit("The clicks command needs NumPy and OpenCV. Run it with the AI service "
                 "environment: uv run --project ../ai-service --frozen python iquana_bench.py clicks ...")
    return np, cv2


def mask_objects(args: argparse.Namespace, np, cv2) -> list[dict]:
    """Reference objects from label images (one PNG per image, named like the image).

    ``instance`` masks hold one id per object. ``semantic`` masks hold one class id per
    pixel, so each connected region of a class counts as one object; touching objects of
    the same class then merge into one, a limit of semantic reference data.
    """
    mask_dir = Path(args.masks)
    wanted = set(args.classes) if args.classes else None
    objects = []
    for image in collect_images(args.images, 0):
        mask_path = mask_dir / f"{Path(image).stem}{args.mask_suffix}.png"
        if not mask_path.exists():
            print(f"No mask for {os.path.basename(image)}; skipped.")
            continue
        labels = cv2.imread(str(mask_path), cv2.IMREAD_UNCHANGED)
        if labels is None or labels.ndim != 2:
            sys.exit(f"Expected a single-channel label image: {mask_path}")
        for value in np.unique(labels):
            value = int(value)
            if value == 0 or value in args.ignore or (wanted is not None and value not in wanted):
                continue
            region = (labels == value).astype(np.uint8)
            if args.mask_type == "instance":
                parts = [region]
            else:
                count, components = cv2.connectedComponents(region, connectivity=8)
                parts = [(components == i).astype(np.uint8) for i in range(1, count)]
            for part in parts:
                if int(part.sum()) >= args.min_area:
                    # Bind the array now; masks from label images are small enough to keep.
                    objects.append({"image": image, "label": f"class {value}",
                                    "area": int(part.sum()),
                                    "mask": (lambda p=part: p.astype(bool))})
    return objects


def coco_objects(args: argparse.Namespace, np, cv2) -> list[dict]:
    """Reference objects from a COCO file, as exported by IQUANA.

    IQUANA writes one polygon per outline, in pixels of the original image, and names
    each image by its file name, so the images are looked up in the ``--images`` folder.
    Masks are drawn only when an object is simulated: a dataset with many polyps on
    large images would not fit in memory as ready-made masks.
    """
    data = json.loads(Path(args.coco).read_text(encoding="utf-8"))
    names = {c["id"]: c["name"] for c in data.get("categories", [])}
    images = {i["id"]: i for i in data.get("images", [])}
    wanted = set(args.labels) if args.labels else None
    image_dir = Path(args.images[0])
    objects, missing = [], set()
    for ann in data.get("annotations", []):
        label = names.get(ann.get("category_id"), "unlabelled")
        if wanted is not None and label not in wanted:
            continue
        polygons = ann.get("segmentation")
        if ann.get("iscrowd") or not isinstance(polygons, list) or not polygons:
            continue  # RLE "crowd" regions are not single objects
        if args.image_ids and ann.get("image_id") not in args.image_ids:
            continue
        info = images.get(ann.get("image_id"))
        if info is None:
            continue
        path = image_dir / info["file_name"]
        if not path.exists():
            missing.add(info["file_name"])
            continue
        # IQUANA's exported "area" is not in pixels, so measure the outline itself
        # (shoelace formula over each polygon).
        area = 0.0
        for polygon in polygons:
            xs, ys = polygon[0::2], polygon[1::2]
            area += abs(sum(xs[i] * ys[i - 1] - xs[i - 1] * ys[i] for i in range(len(xs)))) / 2
        if area < args.min_area:
            continue

        def draw(polygons=polygons, shape=(info["height"], info["width"])):
            mask = np.zeros(shape, dtype=np.uint8)
            for polygon in polygons:
                points = np.array(polygon, dtype=np.float64).reshape(-1, 2)
                cv2.fillPoly(mask, [np.round(points).astype(np.int32)], 1)
            return mask.astype(bool)

        objects.append({"image": str(path.resolve()), "label": label,
                        "area": round(area, 1), "annotation": ann.get("id"),
                        "mask": draw})
    if missing:
        print(f"{len(missing)} image(s) of the COCO file are not in {image_dir}; "
              f"their objects are skipped (e.g. {sorted(missing)[0]}).")
    return objects


def next_click(target, predicted, np, cv2) -> tuple[int, int, bool] | None:
    """Place the next simulated click, following the usual protocol for interactive
    segmentation benchmarks: click in the larger error region, at the point farthest
    from that region's border.

    Missed object pixels give a positive click, wrongly included pixels a negative one.
    Padding by one pixel makes the image edge count as a border, so clicks do not land
    on the edge. Returns None when the prediction is already exact.
    """
    best = None
    for region, positive in ((target & ~predicted, True), (predicted & ~target, False)):
        if not region.any():
            continue
        padded = np.pad(region.astype(np.uint8), 1)
        distance = cv2.distanceTransform(padded, cv2.DIST_L2, 5)[1:-1, 1:-1]
        y, x = np.unravel_index(int(np.argmax(distance)), distance.shape)
        if best is None or distance[y, x] > best[0]:
            best = (float(distance[y, x]), int(x), int(y), positive)
    return None if best is None else best[1:]


def rasterise_best(reply: dict, shape: tuple[int, int], np, cv2):
    """Turn the service's candidate outlines into a mask, keeping the candidate with the
    highest confidence, as the backend does (``select_best_prompted_contour``)."""
    height, width = shape
    predicted = np.zeros(shape, dtype=np.uint8)
    candidates = [c for c in (reply.get("result") or []) if c.get("x") and c.get("y")]
    if candidates:
        best = max(candidates, key=lambda c: c.get("confidence", 0.0))
        # Outlines are normalised to 0..1; scale back to the reference mask's pixels.
        points = np.stack([np.array(best["x"]) * width, np.array(best["y"]) * height], axis=1)
        cv2.fillPoly(predicted, [np.round(points).astype(np.int32)], 1)
    return predicted.astype(bool)


def intersection_over_union(target, predicted) -> float:
    union = (target | predicted).sum()
    return float((target & predicted).sum() / union) if union else 1.0


def save_debug_image(path: Path, image_path: str, target, predicted, points, np, cv2) -> None:
    """Draw the reference (green), the last prediction (red) and the clicks (blue positive,
    orange negative) on the image, as a full view and a close-up around the object.

    Used to check that clicks, reference and prediction line up before a long run.
    """
    image = cv2.imread(image_path)
    if image is None:
        return
    height, width = target.shape
    if image.shape[:2] != (height, width):
        image = cv2.resize(image, (width, height))
    for mask, colour in ((target, (0, 200, 0)), (predicted, (0, 0, 255))):
        contours, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        cv2.drawContours(image, contours, -1, colour, max(2, width // 800))
    for point in points:
        centre = (int(point["x"] * width), int(point["y"] * height))
        cv2.circle(image, centre, max(4, width // 300), (255, 120, 0) if point["label"] else (0, 140, 255), -1)
    ys, xs = np.nonzero(target)
    pad = max(int(xs.max() - xs.min()), int(ys.max() - ys.min()), 50) * 2
    crop = image[max(0, ys.min() - pad):ys.max() + pad, max(0, xs.min() - pad):xs.max() + pad]
    full = cv2.resize(image, (1600, int(1600 * height / width)))
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path.with_name(path.stem + "_full.jpg")), full)
    cv2.imwrite(str(path.with_name(path.stem + "_zoom.jpg")), crop)


def reference_box(target, pad: float, np) -> dict:
    """A box around the reference object, as a person would drag it in the editor.

    ``pad`` widens each side by that fraction of the object's size, because a person
    rarely drags a pixel-tight box. Coordinates are normalised to 0..1.
    """
    height, width = target.shape
    ys, xs = np.nonzero(target)
    min_x, max_x, min_y, max_y = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    dx, dy = (max_x - min_x) * pad, (max_y - min_y) * pad
    return {"min_x": max(0.0, (min_x - dx) / width), "min_y": max(0.0, (min_y - dy) / height),
            "max_x": min(1.0, (max_x + dx) / width), "max_y": min(1.0, (max_y + dy) / height)}


def cmd_clicks(args: argparse.Namespace) -> None:
    """Simulate a person clicking until the outline matches a reference outline.

    Each request sends all clicks made so far, as the annotation editor does for a new
    object, and no previous mask. The run for an object stops when the overlap reaches
    the highest target or after ``--max-clicks`` clicks. ``report`` turns the recorded
    overlaps into clicks-to-target numbers and an estimated annotation time.

    Objects are shuffled with a fixed seed before ``--max-objects`` are taken, so the
    sample spreads over all images and every model sees the same objects.
    """
    np, cv2 = load_array_libs()
    if bool(args.coco) == bool(args.masks):
        sys.exit("Pass either --coco or --masks.")
    objects = coco_objects(args, np, cv2) if args.coco else mask_objects(args, np, cv2)
    random.Random(args.seed).shuffle(objects)
    objects = objects[:args.max_objects]
    if not objects:
        sys.exit("No reference objects found; check --labels, --classes and --min-area.")
    counts: dict[str, int] = {}
    for obj in objects:
        counts[obj["label"]] = counts.get(obj["label"], 0) + 1
    print("Objects: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    stop_at = max(args.targets)
    out_dir = Path(args.out)
    url = f"{args.ai_url}/prompted-segmentation/inference"
    for model in args.models:
        for number, obj in enumerate(objects, start=1):
            target = obj["mask"]()
            height, width = target.shape
            predicted = np.zeros_like(target)
            points, ious, seconds, areas = [], [], [], []
            box = reference_box(target, args.box_pad, np) if args.first_prompt == "box" else None
            record = {"function": "clicks", "model": model, "phase": "sim",
                      "first_prompt": args.first_prompt,
                      "image": os.path.basename(obj["image"]), "label": obj["label"],
                      "annotation": obj.get("annotation"), "area": obj["area"],
                      "max_clicks": args.max_clicks}
            try:
                # Interactions so far: the box (if any) counts as the first one, so
                # --max-clicks caps the total number of prompts a person gives.
                while len(ious) < args.max_clicks:
                    if box is not None and not ious:
                        prompts = {"box_prompt": box}
                    else:
                        click = next_click(target, predicted, np, cv2)
                        if click is None:
                            break
                        x, y, positive = click
                        # Pixel centre, normalised: the service scales points by its own image size.
                        points.append({"x": (x + 0.5) / width, "y": (y + 0.5) / height,
                                       "label": positive})
                        # The editor keeps the box and sends it with every corrective click.
                        prompts = {"point_prompts": points}
                        if box is not None:
                            prompts["box_prompt"] = box
                    body = {"image_url": obj["image"], "user_id": "benchmark",
                            "model_registry_key": model, "prompts": prompts}
                    reply, took = http_json("POST", url, body=body)
                    predicted = rasterise_best(reply, (height, width), np, cv2)
                    ious.append(round(intersection_over_union(target, predicted), 4))
                    seconds.append(took)
                    areas.append(int(predicted.sum()))
                    if ious[-1] >= stop_at:
                        break
                # Predicted area per click, next to the reference area, helps spot a model
                # that outlines the whole fragment instead of one polyp.
                record.update(ok=True, ious=ious, click_seconds=seconds, predicted_areas=areas)
            except RequestFailed as exc:
                record.update(ok=False, error=str(exc), ious=ious, click_seconds=seconds)
            append_record(out_dir, record)
            if args.debug_images and number <= args.debug_images:
                name = f"{model}_{number:03d}_{Path(obj['image']).stem}"
                save_debug_image(out_dir / "debug" / name, obj["image"], target, predicted,
                                 points, np, cv2)
            unit = "prompts" if box is not None else "clicks"
            last = f"IoU {ious[-1]:.2f} after {len(ious)} {unit}" if ious else "no reply"
            if ious:
                last += f" (area: reference {int(target.sum())}, predicted {areas[-1]})"
            print(f"clicks {model} {number}/{len(objects)} {obj['label']} {record['image']}: "
                  f"{last if record['ok'] else record['error']}")


# ------------------------------------------------------- automatic instance models

def polygon_box(points) -> tuple[int, int, int, int]:
    """Integer bounding box (x0, y0, x1, y1), end-exclusive, around pixel polygon points."""
    xs, ys = points[:, 0], points[:, 1]
    return (int(xs.min()), int(ys.min()), int(xs.max()) + 2, int(ys.max()) + 2)


def crop_instance(polygons: list, np, cv2) -> dict:
    """Draw one object only inside its bounding box.

    Test photos have hundreds of polyps at 12 megapixels; full-image masks per object
    would need gigabytes, while a box crop needs a few kilobytes.
    """
    boxes = [polygon_box(p) for p in polygons]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    mask = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
    for points in polygons:
        cv2.fillPoly(mask, [np.round(points - [x0, y0]).astype(np.int32)], 1)
    return {"box": (x0, y0, x1, y1), "mask": mask.astype(bool), "area": int(mask.sum())}


def crop_iou(a: dict, b: dict, np) -> float:
    """IoU of two box-cropped masks, computed on the union of their boxes."""
    ax0, ay0, ax1, ay1 = a["box"]
    bx0, by0, bx1, by1 = b["box"]
    if ax0 >= bx1 or bx0 >= ax1 or ay0 >= by1 or by0 >= ay1:
        return 0.0
    x0, y0 = min(ax0, bx0), min(ay0, by0)
    shape = (max(ay1, by1) - y0, max(ax1, bx1) - x0)
    canvases = []
    for item in (a, b):
        canvas = np.zeros(shape, dtype=bool)
        ix0, iy0, ix1, iy1 = item["box"]
        canvas[iy0 - y0:iy1 - y0, ix0 - x0:ix1 - x0] = item["mask"]
        canvases.append(canvas)
    union = (canvases[0] | canvases[1]).sum()
    return float((canvases[0] & canvases[1]).sum() / union) if union else 0.0


def match_instances(references: list[dict], predictions: list[dict], threshold: float,
                    np) -> list[tuple[int, int, float]]:
    """One-to-one matches (reference, prediction, IoU) with IoU of at least ``threshold``.

    Pairs are taken greedily from the highest IoU down. For a threshold of 0.5 or more
    this is the only possible matching, because two outlines that each overlap a third
    by more than half must overlap each other, which instance outlines do not.
    """
    pairs = []
    for p_index, pred in enumerate(predictions):
        for r_index, ref in enumerate(references):
            iou = crop_iou(ref, pred, np)
            if iou >= threshold:
                pairs.append((iou, r_index, p_index))
    used_refs, used_preds, matches = set(), set(), []
    for iou, r_index, p_index in sorted(pairs, reverse=True):
        if r_index in used_refs or p_index in used_preds:
            continue
        used_refs.add(r_index)
        used_preds.add(p_index)
        matches.append((r_index, p_index, round(iou, 4)))
    return matches


def coco_polygons_by_image(path: str, np) -> tuple[dict, dict]:
    """Image records and pixel polygons per image id from a COCO file (polygons only)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    by_image: dict[int, list] = {}
    for ann in data.get("annotations", []):
        polygons = ann.get("segmentation")
        if ann.get("iscrowd") or not isinstance(polygons, list) or not polygons:
            continue
        points = [np.array(p, dtype=np.float64).reshape(-1, 2) for p in polygons if len(p) >= 6]
        if points:
            by_image.setdefault(ann["image_id"], []).append(points)
    return {i["id"]: i for i in data.get("images", [])}, by_image


def uncompressed_rle(polygons: list, height: int, width: int, np, cv2) -> dict:
    """A full-image mask as uncompressed COCO RLE (column-major run lengths).

    The polyp models accept this form for ``parent_regions`` and it needs no
    pycocotools on the client side.
    """
    mask = np.zeros((height, width), dtype=np.uint8)
    for points in polygons:
        cv2.fillPoly(mask, [np.round(points).astype(np.int32)], 1)
    flat = mask.flatten(order="F")
    changes = np.flatnonzero(np.diff(flat)) + 1
    edges = np.concatenate(([0], changes, [flat.size]))
    counts = np.diff(edges).tolist()
    if flat[0] == 1:
        counts = [0] + counts  # COCO RLE always starts with a run of zeros
    return {"size": [height, width], "counts": counts}


def predicted_instances(reply, width: int, height: int, np, cv2) -> list[dict]:
    """Group the returned outlines into one object per model instance.

    The polyp models split an instance with several disconnected parts into several
    outlines that share a ``source_instance_id``; scoring them as one object matches
    the model's own detection. Outlines without an id count as objects of their own.
    """
    contours = reply.get("contours") if isinstance(reply, dict) else reply
    groups: dict[str, list] = {}
    for index, contour in enumerate(contours or []):
        if not contour.get("x") or not contour.get("y") or len(contour["x"]) < 3:
            continue
        points = np.stack([np.array(contour["x"]) * width, np.array(contour["y"]) * height], axis=1)
        key = contour.get("source_instance_id") or f"outline-{index}"
        groups.setdefault(key, []).append(points)
    return [crop_instance(polygons, np, cv2) for polygons in groups.values()]


def save_instance_debug(path: Path, image_path: str, references: list[dict],
                        predictions: list[dict], np, cv2) -> None:
    """Reference outlines in green and predicted outlines in red, at reduced size."""
    image = cv2.imread(image_path)
    if image is None:
        return
    thickness = max(2, image.shape[1] // 1000)
    for items, colour in ((references, (0, 200, 0)), (predictions, (0, 0, 255))):
        for item in items:
            x0, y0, _, _ = item["box"]
            contours, _ = cv2.findContours(item["mask"].astype(np.uint8), cv2.RETR_EXTERNAL,
                                           cv2.CHAIN_APPROX_NONE)
            cv2.drawContours(image, [c + [x0, y0] for c in contours], -1, colour, thickness)
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), cv2.resize(image, (2000, int(2000 * image.shape[0] / image.shape[1]))))


def cmd_instances(args: argparse.Namespace) -> None:
    """Run automatic instance models (e.g. the polyp models) on every image of a COCO file
    and score their outlines against the reference outlines.

    The outlines the service returns are what IQUANA saves, so they are scored rather
    than the raw model masks. With ``--regions`` the models search only inside those
    outlines (for example coral fragments), as with "Use hierarchy" in the editor.
    The first request per model is a warm-up and is not recorded, so recorded times
    exclude loading the model.
    """
    np, cv2 = load_array_libs()
    images, references = coco_polygons_by_image(args.coco, np)
    regions = coco_polygons_by_image(args.regions, np)[1] if args.regions else {}
    image_dir = Path(args.images)
    todo = [(image_id, info) for image_id, info in sorted(images.items())
            if (image_dir / info["file_name"]).exists()]
    if len(todo) < len(images):
        print(f"{len(images) - len(todo)} image(s) of the COCO file are not in {image_dir}; skipped.")
    if not todo:
        sys.exit("No images to run.")
    roi = "regions" if args.regions else "whole_image"
    # The models only copy the label id into their outlines; any id works for scoring.
    label = {"id": 1, "dataset_id": 0, "name": args.label_name, "value": 1}
    url = f"{args.ai_url}/instance-segmentation/inference"
    out_dir = Path(args.out)
    for model in args.models:
        for index, (image_id, info) in enumerate([todo[0]] + todo):
            path = str((image_dir / info["file_name"]).resolve())
            height, width = info["height"], info["width"]
            parameters = {}
            if args.threshold is not None:
                parameters["threshold"] = args.threshold
            if args.regions:
                parameters["parent_regions"] = [
                    uncompressed_rle(p, height, width, np, cv2) for p in regions.get(image_id, [])]
            body = {"image_url": path, "user_id": "benchmark", "model_registry_key": model,
                    "label": label, "parameters": parameters}
            refs = [crop_instance(p, np, cv2) for p in references.get(image_id, [])]
            record = {"function": "instances", "model": model, "phase": "warm", "roi": roi,
                      "image": info["file_name"], "references": len(refs),
                      "match_iou": args.match_iou}
            try:
                reply, seconds = http_json("POST", url, body=body)
            except RequestFailed as exc:
                record.update(ok=False, error=str(exc))
                if index > 0:
                    append_record(out_dir, record)
                print(f"instances {model} [{roi}] {info['file_name']}: {exc}")
                continue
            if index == 0:
                print(f"instances {model} [{roi}] warm-up {seconds:.1f}s (not recorded)")
                continue
            preds = predicted_instances(reply, width, height, np, cv2)
            matches = match_instances(refs, preds, args.match_iou, np)
            record.update(ok=True, seconds=seconds, predictions=len(preds),
                          true_positives=len(matches),
                          false_positives=len(preds) - len(matches),
                          false_negatives=len(refs) - len(matches),
                          matched_ious=[m[2] for m in matches])
            append_record(out_dir, record)
            if args.debug_images and index <= args.debug_images:
                name = f"{model}_{roi}_{Path(info['file_name']).stem}.jpg"
                save_instance_debug(out_dir / "debug" / name, path, refs, preds, np, cv2)
            print(f"instances {model} [{roi}] {index}/{len(todo)} {info['file_name']}: "
                  f"{len(refs)} reference, {len(preds)} predicted, {len(matches)} matched, "
                  f"{seconds:.1f}s")


# ------------------------------------------------------------------- backend runs

def parse_time(value: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if value else None


def cmd_batch_job(args: argparse.Namespace) -> None:
    """Record the timings of a finished batch inference job.

    The backend stores how long each work item (one plan step on one image) took, plus
    when the whole job started and finished. Reading them back measures a real job, run
    the normal way from the user interface, without extra timing code in the service.
    """
    token = backend_token(args)
    base = f"{args.backend_url}/inference/jobs/{args.job_id}"
    job, _ = http_json("GET", base, token=token)
    # Terminal states from app/database/inference_jobs.py (TERMINAL_JOB_STATUSES); only these
    # two mean every item ran.
    if job.get("status") not in {"succeeded", "partial"}:
        print(f"Note: job status is '{job.get('status')}'; timings may be incomplete.")
    # The endpoint returns at most 1000 items; enough for a benchmark-sized job.
    items, _ = http_json("GET", f"{base}/items?limit=1000", token=token)
    out_dir = Path(args.out)
    models = {s.get("model_registry_key") for s in job.get("steps", []) if isinstance(s, dict)}
    for item in items:
        if item.get("duration_ms") is None:
            continue
        append_record(out_dir, {
            "function": "batch_item", "model": item.get("model_registry_key"),
            "phase": "warm", "ok": item.get("status") != "failed",
            "seconds": item["duration_ms"] / 1000, "job_id": args.job_id,
            "image_id": item.get("image_id"), "label": item.get("label_name"),
        })
    started, finished = parse_time(job.get("started_at")), parse_time(job.get("finished_at"))
    if started and finished:
        wall = (finished - started).total_seconds()
        images = job.get("image_count") or 0
        append_record(out_dir, {
            "function": "batch_job", "model": ",".join(sorted(m for m in models if m)) or None,
            "phase": "job", "ok": True, "seconds": wall, "job_id": args.job_id,
            "images": images, "units": job.get("total_units"),
            "images_per_minute": (images / wall * 60) if wall > 0 else None,
        })
        print(f"Job {args.job_id}: {images} images in {wall:.1f}s")
    print(f"Recorded {len(items)} work items from job {args.job_id}.")


def cmd_queue(args: argparse.Namespace) -> None:
    """Time building the annotation queue for each ordering method.

    Building a queue saves it for the logged-in user and replaces any queue that user
    had, so run this with a dedicated benchmark account. Methods that need embeddings or
    model scores read data prepared earlier; prepare the dataset in the user interface
    first, or the build fails or skips images.
    """
    token = backend_token(args)
    url = f"{args.backend_url}/annotation-queue/datasets/{args.dataset_id}"
    summary, _ = http_json("GET", f"{url}/summary", token=token)
    total = (summary.get("summary") or {}).get("total")
    out_dir = Path(args.out)
    for method in args.methods:
        settings = {"method": method, "embedding_model": args.embedding_model,
                    "trained_model": args.trained_model, "show_builder": True}
        for index in range(args.runs):
            record = {"function": "queue_build", "model": method, "phase": "warm",
                      "dataset_id": args.dataset_id, "dataset_images": total}
            try:
                reply, seconds = http_json("POST", url, body=settings, token=token)
                record.update(ok=True, seconds=seconds,
                              queued=(reply.get("queue") or {}).get("total"))
            except RequestFailed as exc:
                record.update(ok=False, error=str(exc))
            append_record(out_dir, record)
            status = f"{record['seconds']:.3f}s" if record["ok"] else record["error"]
            print(f"queue {method} #{index} ({total} images) {status}")


# ---------------------------------------------------------------- host and report

def run_quiet(command: list[str]) -> str | None:
    if not shutil.which(command[0]):
        return None
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def cmd_hardware(args: argparse.Namespace) -> None:
    """Save the host description that belongs next to the results table."""
    info = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpu": run_quiet(["lscpu"]) or platform.processor(),
        "cpu_count": os.cpu_count(),
        "memory": run_quiet(["free", "-g"]),
        "gpu": run_quiet(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                          "--format=csv,noheader"]),
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "hardware.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in info.items() if k != "cpu"}, indent=2))


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile; simple and exact enough for tens of runs."""
    ordered = sorted(values)
    rank = max(1, round(fraction * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def cmd_report(args: argparse.Namespace) -> None:
    """Summarise all recorded runs into a Markdown table and a CSV file."""
    path = Path(args.out) / "runs.jsonl"
    if not path.exists():
        sys.exit(f"No results at {path}.")
    groups: dict[tuple, list[float]] = {}
    failures: dict[tuple, int] = {}
    click_records: list[dict] = []
    instance_records: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record["function"] == "clicks":
            click_records.append(record)
            continue
        if record["function"] == "instances":
            # Scored separately below; the time per image still goes into the runtime table.
            instance_records.append(record)
            model = f"{record.get('model')} ({record.get('roi')})"
            key = ("instances", model, record.get("phase") or "-")
            if record.get("ok"):
                groups.setdefault(key, []).append(record["seconds"])
            else:
                failures[key] = failures.get(key, 0) + 1
            continue
        model = record.get("model") or "-"
        if record.get("prompt"):
            # Point and box prompts are separate rows: the model does different work for each.
            model = f"{model} ({record['prompt']})"
        key = (record["function"], model, record.get("phase") or "-")
        if record.get("ok") and record.get("seconds") is not None:
            groups.setdefault(key, []).append(record["seconds"])
        else:
            failures[key] = failures.get(key, 0) + 1
    rows = []
    for key in sorted(set(groups) | set(failures)):
        values = groups.get(key, [])
        rows.append({
            "function": key[0], "model": key[1], "phase": key[2], "runs": len(values),
            "failed": failures.get(key, 0),
            "median_s": round(statistics.median(values), 3) if values else None,
            "p95_s": round(percentile(values, 0.95), 3) if len(values) >= 2 else None,
            "max_s": round(max(values), 3) if values else None,
        })
    header = ["function", "model", "phase", "runs", "failed", "median_s", "p95_s", "max_s"]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join("" if r[h] is None else str(r[h]) for h in header) + " |"
              for r in rows]
    table = "\n".join(lines)
    (Path(args.out) / "summary.md").write_text(table + "\n", encoding="utf-8")
    with open(Path(args.out) / "summary.csv", "w", encoding="utf-8") as handle:
        handle.write(",".join(header) + "\n")
        for r in rows:
            handle.write(",".join("" if r[h] is None else str(r[h]) for h in header) + "\n")
    if rows:
        print(table)
    if click_records:
        report_clicks(click_records, args)
    if instance_records:
        report_instances(instance_records, Path(args.out))


def report_instances(records: list[dict], out_dir: Path) -> None:
    """Detection scores per model and search area, summed over all images.

    Precision = matched / predicted, recall = matched / reference, F1 their harmonic
    mean. Matched IoU says how well the found objects fit their reference outlines.
    """
    by_group: dict[tuple[str, str], list[dict]] = {}
    for record in records:
        if record.get("ok"):
            by_group.setdefault((record["model"], record["roi"]), []).append(record)
    header = ["model", "roi", "images", "references", "predictions", "matched", "precision",
              "recall", "f1", "mean_matched_iou", "median_s_per_image", "match_iou"]
    rows = []
    for (model, roi), items in sorted(by_group.items()):
        tp = sum(r["true_positives"] for r in items)
        predicted = sum(r["predictions"] for r in items)
        reference = sum(r["references"] for r in items)
        precision = tp / predicted if predicted else 0.0
        recall = tp / reference if reference else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        ious = [v for r in items for v in r["matched_ious"]]
        rows.append({"model": model, "roi": roi, "images": len(items), "references": reference,
                     "predictions": predicted, "matched": tp, "precision": round(precision, 3),
                     "recall": round(recall, 3), "f1": round(f1, 3),
                     "mean_matched_iou": round(statistics.mean(ious), 3) if ious else None,
                     "median_s_per_image": round(statistics.median(r["seconds"] for r in items), 2),
                     "match_iou": items[0].get("match_iou")})
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join("" if r[h] is None else str(r[h]) for h in header) + " |"
              for r in rows]
    table = "\n".join(lines)
    (out_dir / "instances_summary.md").write_text(table + "\n", encoding="utf-8")
    print()
    print(table)


def clicks_to_reach(ious: list[float], target: float, max_clicks: int) -> tuple[int, bool]:
    """Number of clicks until the overlap first reaches ``target``.

    An object that never reaches it counts as ``max_clicks``, the usual convention for
    the NoC (number of clicks) metric, so hard objects are not silently dropped.
    """
    for index, value in enumerate(ious, start=1):
        if value >= target:
            return index, True
    return max_clicks, False


def report_clicks(records: list[dict], args: argparse.Namespace) -> None:
    """Summarise the click simulation and estimate the annotation time per object.

    Estimated time = T_loc + clicks x (T_click + median response time). T_loc (finding
    the object) and T_click (one click) are human times taken from the literature, not
    measured here; only the clicks and the response time come from this run.
    """
    # One row per model and label: corals and polyps need different clicks and targets.
    by_group: dict[tuple[str, str], list[dict]] = {}
    for record in records:
        if record.get("ok") and record.get("ious"):
            key = (record["model"], record.get("label") or "-",
                   record.get("first_prompt") or "point")
            by_group.setdefault(key, []).append(record)
    failed = sum(1 for r in records if not r.get("ok"))
    targets = sorted(args.targets)
    header = ["model", "label", "first_prompt", "objects", "iou_1_click", "iou_final"]
    for t in targets:
        pct = round(t * 100)
        header += [f"noc_{pct}", f"reached_{pct}_pct", f"est_time_{pct}_s"]
    header += ["median_click_s"]
    rows = []
    for (model, label, first), items in sorted(by_group.items()):
        latency = statistics.median(s for r in items for s in r["click_seconds"])
        row = {"model": model, "label": label, "first_prompt": first, "objects": len(items),
               "iou_1_click": round(statistics.mean(r["ious"][0] for r in items), 3),
               # Mean overlap after the last prompt: for objects that rarely reach the
               # targets (small polyps), this says how close the model gets.
               "iou_final": round(statistics.mean(r["ious"][-1] for r in items), 3),
               "median_click_s": round(latency, 3)}
        for t in targets:
            pct = round(t * 100)
            results = [clicks_to_reach(r["ious"], t, r["max_clicks"]) for r in items]
            noc = statistics.mean(n for n, _ in results)
            row[f"noc_{pct}"] = round(noc, 2)
            row[f"reached_{pct}_pct"] = round(100 * sum(ok for _, ok in results) / len(results), 1)
            if first == "box":
                # The box replaces finding the object and the first click.
                estimate = args.t_box + latency + (noc - 1) * (args.t_click + latency)
            else:
                estimate = args.t_loc + noc * (args.t_click + latency)
            row[f"est_time_{pct}_s"] = round(estimate, 1)
        rows.append(row)
    lines = [f"Estimated time (point start) = {args.t_loc} s + clicks x ({args.t_click} s + median click time); "
             f"(box start) = {args.t_box} s + response + further clicks x ({args.t_click} s + response). "
             f"manual outline: {args.t_manual} s. Failed objects (service error): {failed}.", "",
             "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(str(r[h]) for h in header) + " |" for r in rows]
    table = "\n".join(lines)
    (Path(args.out) / "clicks_summary.md").write_text(table + "\n", encoding="utf-8")
    with open(Path(args.out) / "clicks_summary.csv", "w", encoding="utf-8") as handle:
        handle.write(",".join(header) + "\n")
        for r in rows:
            handle.write(",".join(str(r[h]) for h in header) + "\n")
    print()
    print(table)


# ---------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", default="results", help="Folder for runs.jsonl and summaries.")
    parser.add_argument("--ai-url", default=os.environ.get("AI_SERVICE_URL", DEFAULT_AI_URL))
    parser.add_argument("--backend-url", default=os.environ.get("BACKEND_URL", DEFAULT_BACKEND_URL))
    parser.add_argument("--username", help="Backend account to log in with (benchmark account).")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("hardware", help="Record GPU, CPU and memory.").set_defaults(func=cmd_hardware)
    sub.add_parser("models", help="List ready AI-service models.").set_defaults(func=cmd_models)

    for name, func, help_text in (("prompt", cmd_prompt, "Time prompt-to-outline calls."),
                                  ("embed", cmd_embed, "Time image embedding calls.")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--models", nargs="+", required=True, help="Model registry keys.")
        p.add_argument("--images", nargs="+", required=True,
                       help="Image files or folders, as paths the AI service can read.")
        p.add_argument("--max-images", type=int, default=50)
        p.add_argument("--runs", type=int, default=50, help="Recorded runs per model.")
        p.add_argument("--warmup", type=int, default=0,
                       help="Extra unrecorded calls after the first one.")
        if name == "prompt":
            p.add_argument("--prompt", choices=("point", "box"), default="point")
        p.set_defaults(func=func)

    p = sub.add_parser("batch-job", help="Record timings of a finished batch job.")
    p.add_argument("--job-id", type=int, required=True)
    p.set_defaults(func=cmd_batch_job)

    p = sub.add_parser("queue", help="Time building the annotation queue.")
    p.add_argument("--dataset-id", type=int, required=True)
    p.add_argument("--methods", nargs="+",
                   default=["as_uploaded", "random", "diversity", "density", "uncertainty"])
    p.add_argument("--embedding-model", default="dinov3")
    p.add_argument("--trained-model", help="Registry key of the model used for uncertainty.")
    p.add_argument("--runs", type=int, default=5)
    p.set_defaults(func=cmd_queue)

    p = sub.add_parser("clicks", help="Simulate clicking against reference outlines.")
    p.add_argument("--models", nargs="+", required=True, help="Prompted model registry keys.")
    p.add_argument("--images", nargs="+", required=True,
                   help="Image folder (with --coco) or image files and folders (with --masks), "
                        "as paths the AI service can read.")
    p.add_argument("--coco", help="COCO file exported from IQUANA (reference outlines).")
    p.add_argument("--labels", nargs="+",
                   help="With --coco: label names to use, e.g. 'Coral Fragment' (default: all).")
    p.add_argument("--image-ids", nargs="+", type=int,
                   help="With --coco: only these IQUANA image ids (the number at the end of "
                        "the editor URL).")
    p.add_argument("--masks", help="Folder of label PNGs named like the image plus --mask-suffix.")
    p.add_argument("--mask-suffix", default="", help="Text between the image name and '.png'.")
    p.add_argument("--mask-type", choices=("semantic", "instance"), default="semantic")
    p.add_argument("--classes", nargs="+", type=int,
                   help="With --masks: label values to use as objects (default: all non-zero).")
    p.add_argument("--ignore", nargs="+", type=int, default=[],
                   help="With --masks: label values to skip, for example an 'unlabelled' class.")
    p.add_argument("--min-area", type=float, default=64,
                   help="Smallest object in pixels (default 64, about 8 x 8).")
    p.add_argument("--max-objects", type=int, default=200,
                   help="Objects per run, sampled across all images.")
    p.add_argument("--seed", type=int, default=0, help="Seed for the object sample.")
    p.add_argument("--max-clicks", type=int, default=20)
    p.add_argument("--first-prompt", choices=("point", "box"), default="point",
                   help="Start each object with a click (default) or a dragged box, then "
                        "corrective clicks. Use box for small objects such as polyps.")
    p.add_argument("--box-pad", type=float, default=0.05,
                   help="With a box: widen each side by this fraction of the object size.")
    p.add_argument("--debug-images", type=int, default=0,
                   help="Save overlay pictures for the first N objects to <out>/debug.")
    p.add_argument("--targets", nargs="+", type=float, default=[0.80, 0.85, 0.90],
                   help="Overlap (IoU) targets; the run per object stops at the highest.")
    p.set_defaults(func=cmd_clicks)

    p = sub.add_parser("instances", help="Score automatic instance models against a COCO file.")
    p.add_argument("--models", nargs="+", required=True, help="Instance model registry keys.")
    p.add_argument("--coco", required=True, help="COCO file with the reference outlines.")
    p.add_argument("--images", required=True,
                   help="Folder with the COCO file's images, as a path the AI service can read.")
    p.add_argument("--regions", help="COCO file of outlines to search inside (e.g. coral "
                                     "fragments); default: the whole image.")
    p.add_argument("--label-name", default="Coral Polyp",
                   help="Label name sent with each request; the models require a label.")
    p.add_argument("--threshold", type=float,
                   help="Confidence threshold to send (default: the model's own default).")
    p.add_argument("--match-iou", type=float, default=0.5,
                   help="IoU at which a prediction counts as finding a reference object.")
    p.add_argument("--debug-images", type=int, default=0,
                   help="Save overlay pictures for the first N images to <out>/debug.")
    p.set_defaults(func=cmd_instances)

    p = sub.add_parser("report", help="Summarise recorded runs.")
    p.add_argument("--targets", nargs="+", type=float, default=[0.80, 0.85, 0.90])
    # Human interaction times used by Yang et al. (2026), from SAM 2 and EVA-VOS.
    p.add_argument("--t-loc", type=float, default=1.0, help="Seconds to find the object.")
    p.add_argument("--t-click", type=float, default=1.5, help="Seconds per click.")
    # Placeholder until checked in the literature; pass the verified value explicitly.
    p.add_argument("--t-box", type=float, default=7.0, help="Seconds to drag a box (to be verified).")
    p.add_argument("--t-manual", type=float, default=80.0,
                   help="Seconds for a manual full outline, for comparison.")
    p.set_defaults(func=cmd_report)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

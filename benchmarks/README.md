# IQUANA runtime benchmark

`iquana_bench.py` measures how long IQUANA's main functions take on the machine that hosts it. It also simulates a person clicking, to count how many clicks an outline needs. All commands except `clicks` use only the Python standard library.

| Command | Measures |
|---|---|
| `hardware` | GPU, CPU and memory of the host |
| `models` | Which models the AI service can serve right now |
| `prompt` | Time from a point or box prompt to the returned outline, per model |
| `embed` | Whole-image embedding time |
| `batch-job` | Per-image time and total time of a finished batch inference job |
| `queue` | Time to build the annotation queue for each ordering method |
| `clicks` | Simulated clicks until the outline matches a reference mask, and the response time of each click |
| `instances` | Automatic instance models (e.g. the polyp models) on every image of a COCO file: precision, recall and F1 against the reference outlines, and time per image |
| `report` | Median, 95th percentile and maximum per function and model, plus the click summary |

All results go to one folder (`--out`, default `results`): `runs.jsonl` holds every run, and `report` writes `summary.md` and `summary.csv`, plus `clicks_summary.md` and `clicks_summary.csv` when click runs exist, and `instances_summary.md` when instance runs exist.

## Before you start

- **Run it on the IQUANA host.** The AI service accepts local connections only, and it reads images from the paths it is given.
- **Use a dedicated benchmark account** for `batch-job` and `queue`. Building a queue replaces the account's saved queue for that dataset.
- **Pick one real dataset**, ideally with at least 50 images. Note its dataset id from the URL in the browser.
- **Image paths** must be paths the AI service can read. Use the image folder of that dataset on the server (the `file_path` stored for each image).
- **Keep the GPU otherwise idle** while measuring, and note anything else that was running.
- The backend token is read from `IQUANA_TOKEN`, or the script asks for the password at a hidden prompt (`--username`). Neither is printed or saved.

Default addresses are `http://localhost:8004` (AI service) and `http://localhost:8000` (backend). Change them with `--ai-url` and `--backend-url` if your installation uses other ports.

## Steps

Run from this folder. `IMAGES` is the image folder of the chosen dataset.

```bash
python3 iquana_bench.py hardware
python3 iquana_bench.py models
```

**1. Cold start, then interactive prompts.** Restart the AI service first, so the first prompt includes loading the model. Use the default prompted model, plus the smallest and largest SAM 2.1.

```bash
../iquana.sh restart ai-service
python3 iquana_bench.py prompt --models sam2-1-tiny --images "$IMAGES" --runs 50 --warmup 3
python3 iquana_bench.py prompt --models sam2-1-large --images "$IMAGES" --runs 50 --warmup 3
```

Add the default model the same way if it is not one of these. Restart the AI service before each model if you want a cold start for each.

**2. Image embedding.**

```bash
python3 iquana_bench.py embed --models dinov3 --images "$IMAGES" --runs 50 --warmup 3
```

**3. Batch inference.** In the browser, run a normal batch job on the chosen dataset (about 50 images, default model). When it has finished, find its job id (in the browser's network tab, or from `GET /inference/jobs`), then:

```bash
python3 iquana_bench.py --username benchmark batch-job --job-id JOB_ID
```

**4. Active learning queue.** In the browser, prepare the dataset for the queue first, so that embeddings and model scores exist. Then time each method:

```bash
python3 iquana_bench.py --username benchmark queue --dataset-id DATASET_ID \
  --trained-model TRAINED_MODEL_KEY --runs 5
```

Repeat for other datasets of different sizes if available.

**5. Click simulation.** This needs reference outlines plus NumPy and OpenCV, so run it with the AI service environment. Two reference sets, each exported from IQUANA as a COCO ZIP with images (`GET /datasets/{id}/coco`):

- **Corals:** the new hand-traced dataset. The default export (only reviewed outlines on finished images) is right.
- **Polyps:** the Study Dataset, polyp label only. Its images are not finished, so switch both filters off: `?exclude_not_fully_annotated=false&exclude_unreviewed=false&label_ids=POLYP_LABEL_ID`.

```bash
curl -s -H "Authorization: Bearer $IQUANA_TOKEN" -o corals.zip "http://localhost:8000/datasets/CORAL_DATASET_ID/coco"
curl -s -H "Authorization: Bearer $IQUANA_TOKEN" -o polyps.zip "http://localhost:8000/datasets/STUDY_DATASET_ID/coco?exclude_not_fully_annotated=false&exclude_unreviewed=false&label_ids=POLYP_LABEL_ID"
mkdir corals polyps && (cd corals && unzip -q ../corals.zip) && (cd polyps && unzip -q ../polyps.zip)
```

Point `--images` at the folder in each ZIP that holds the image files, and `--coco` at its JSON file. Then, for each set:

```bash
uv run --project ../ai-service --frozen python iquana_bench.py clicks \
  --models sam2-1-tiny sam2-1-large --images corals/IMAGE_FOLDER --coco corals/ANNOTATIONS.json \
  --labels "Coral Fragment" --max-objects 200
uv run --project ../ai-service --frozen python iquana_bench.py clicks \
  --models sam2-1-tiny sam2-1-large --images polyps/IMAGE_FOLDER --coco polyps/ANNOTATIONS.json \
  --labels "Coral Polyp" --max-objects 150
```

The script prints how many objects it found per label before it starts. Objects are sampled across all images with a fixed seed, so every model gets the same objects. Each object needs up to 20 calls; try `--max-objects 10` first to check that it runs.

Label PNGs (for example a public dataset) also work: use `--masks FOLDER` instead of `--coco`, see `--help`.

**5b. Automatic polyp models.** Score the trained polyp models against a held-out COCO test split, once on the whole image and once only inside the coral fragment outlines (`--regions`, as with "Use hierarchy" in the editor). This also needs NumPy and OpenCV. The first request per model is a warm-up and is not recorded.

```bash
uv run --project ../ai-service --frozen python iquana_bench.py instances \
  --models yolo_polyp_v3_c_seed1 cpsam_polyp_v3_b_seed17 \
  --coco SPLIT/annotations/test/polyps.json --images SPLIT/images/test --debug-images 2
uv run --project ../ai-service --frozen python iquana_bench.py instances \
  --models yolo_polyp_v3_c_seed1 cpsam_polyp_v3_b_seed17 \
  --coco SPLIT/annotations/test/polyps.json --images SPLIT/images/test \
  --regions SPLIT/annotations/test/fragments.json
```

A prediction counts as a found polyp if its IoU with a reference outline is at least `--match-iou` (default 0.5), one prediction per reference. Use only images the models were not trained on.

**6. Summary.**

```bash
python3 iquana_bench.py report
```

Send `results/summary.md`, `results/clicks_summary.md` and `results/hardware.json` for the paper. `runs.jsonl` keeps the raw numbers, so the report can be rebuilt at any time.

## What the numbers mean

- `first` is the first call per model in a run of the script; after a restart it includes model loading.
- `warm` calls run with the model already loaded.
- Prompt and embedding times are measured at the AI service. They do not include the backend or the browser.
- `batch_item` is the time the backend recorded for one work item (one plan step on one image). `batch_job` is the whole job, from start to finish.
- Prompts are fixed (image centre), because the benchmark measures speed, not outline quality.

## Running against an installation started by `iquana.sh`

When IQUANA runs as its own system user, run the script as that user with the AI service's environment, so the service can read the images and NumPy and OpenCV are available, for example:

```bash
sudo -u iquana /path/to/iquana-tool/ai-service/.venv/bin/python iquana_bench.py \
  --ai-url http://127.0.0.1:8014 --out /tmp/iquana-bench/run clicks ...
```

The image folders and the `--out` folder must be readable and writable for that user.

## Click simulation

- The first click goes to the centre of the object (the point farthest from its border). Each next click goes into the largest wrong area: a positive click where the object was missed, a negative click where too much was included. This is the usual protocol in interactive segmentation papers.
- Every request sends all clicks so far, as the editor does for a new object, and the outline with the highest confidence is kept, as the backend does.
- Each object is scored on its own, so images need not be fully annotated; every reference outline must be accurate.
- An object stops when it reaches the highest target overlap (default 90%) or after `--max-clicks` (default 20).
- `noc_80`, `noc_85` and `noc_90` are the mean number of clicks to reach 80%, 85% and 90% overlap (IoU, intersection over union), one row per model and label. An object that never gets there counts as `--max-clicks`; `reached_..._pct` says how many did get there. The paper uses 85% and 90% for corals, and also 80% for polyps (small objects with blurry edges).
- `est_time_..._s` = 1 s to find the object + clicks x (1.5 s per click + median response time). The 1 s and 1.5 s are human times from the literature (as used by Yang et al., *Live Interactive Training for Video Segmentation*, 2026, who take them from SAM 2 and EVA-VOS), not measured here; change them with `report --t-loc --t-click`. Report the result as an estimate, not a user measurement.

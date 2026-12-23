<div align="center" markdown>

# Export Point Clouds to LAS / LAZ / PLY

<p align="center">
  <a href="#Overview">Overview</a> •
  <a href="#How-To-Run">How To Run</a> •
  <a href="#Output">Output</a> •
  <a href="#Classes-and-objects">Classes and objects</a> •
  <a href="#Notes">Notes</a>
</p>

[![](https://img.shields.io/badge/supervisely-ecosystem-brightgreen)](https://ecosystem.supervisely.com/apps/supervisely-ecosystem/export-pointclouds-to-las)
[![](https://img.shields.io/badge/slack-chat-green.svg?logo=slack)](https://supervisely.com/slack)
![GitHub release (latest SemVer)](https://img.shields.io/github/v/release/supervisely-ecosystem/export-pointclouds-to-las)

</div>

# Overview

Exports a **point cloud** project (or one dataset with its nested datasets) for tools outside Supervisely: **one file
per point cloud** with its **labeled points** (default) or **every point**, at full resolution, each with its
**class** and its **object**, as **LAZ** (default), **LAS** or **PLY**.

- Each point gets the class index of the object it belongs to in `classification` and the object's number in
  `instance_id`. A point no object holds is left out, or, with **All points**, written with class 0, instance 0.
- The point's own values are kept: colour, intensity and the scan's other attributes (normals, curvature, …).
- Large streamed point clouds (imported as an octree) are read where Supervisely serves them, labelled by their
  segmentation objects, and sent to Team Files as they are written: the size of the cloud and of the file changes
  neither the disk nor, beyond about 2 GB, the memory the task needs. A generated scan of 728 million points took
  10 MB of disk and at most 1.6 GB of memory in every format tried, for a PLY file of 35 GB too.
- Point cloud files (PCD and the other formats of a regular point cloud project) are exported the same way, labelled
  by the point indices of their segmentation objects.
- Only labeled points: only the parts of a streamed cloud that hold objects are read. A project without point cloud
  classes stops the export at once: nothing could be labelled.

Only point cloud segmentation objects (classes of shape `Point Cloud`) label points. Cuboids and other shapes are
not exported.

# How To Run

1. Open the context menu of a **Point Clouds** project or dataset → `Download as` →
   `Export Point Clouds to LAS / LAZ / PLY`.
2. Choose the format, which points to export (only the labeled ones, or all) and, if needed, the class indices (see
   [below](#Classes-and-objects)), and press **Run**.
3. When the task finishes, download the result from the `Tasks` page, or from `Team Files` → `tmp` → `supervisely` →
   `export` → `Export point clouds to LAS` → `<task id>_<project id>_<project name>/`.

# Output

```
<task id>_<project id>_<project name>/
  <dataset path>/<point cloud name>.laz     one file per point cloud (.las / .ply for the other formats)
  report.json                               the classes and, per point cloud, what was written
```

**LAS / LAZ**: LAS 1.4, point data record format 7.

| Field | Value |
|---|---|
| `X Y Z` | the point's position as Supervisely stores it, on the cloud's position grid (the scale is the grid step, 0.1 mm for a cloud imported with the default precision), so the export rounds nothing |
| `intensity`, `red green blue` | 16-bit: 8-bit colour times 256, intensity in 0..1 times 65535, integer values as they are |
| `classification` | the class index of the point's object; 0 for unlabeled points, which only **All points** writes |
| `instance_id` (extra bytes, `uint32`) | the object's number in its class, 0 for semantic classes and unlabeled points |
| other extra bytes | the scan's attributes, e.g. `normalX normalY normalZ`, in their own type |

LAZ is the LASzip-compatible compressed form of the same file; PDAL, CloudCompare, LAStools and laspy read it.

**PLY**: binary little-endian, `x y z` (`double`), `red green blue`, `intensity`, `classification` (`uchar`),
`instance_id` (`uint`) and the attributes as vertex properties.

Points are written in the order Supervisely stores them, not in the order of the original file. With only labeled
points the header (point count, bounds) describes the points written.

`report.json` lists every class with its index and whether it is semantic, and which points were exported
(`"points": "labeled"` or `"all"`); for every point cloud the points written to its file (`points`, of `totalPoints`
in the cloud) and the points of each class in it, the cloud's labelled and unlabelled points, the points held by
several objects, the points of each object, the file size and the time it took. A cloud without labelled points
gets a file without points.

# Classes and objects

**Class index** (`classification`, 0–255; 0 is the unlabeled points: a class given 0 in the modal is exported as
unlabeled):

1. the index given in the modal window, one `class name: index` per line, for example `pallet: 21`;
2. else the number the class description starts with, followed by `·`, `•`, `∙`, `-` or `.`, for example
   `21 · instance: one object per instance` or `21 - pallet` (a number above 255 stops the export);
3. else the next free number in the order of the project's classes, from 1. When some classes take their index from
   their description and others from this order, the task log warns: the ordered numbers change when classes are
   added or reordered.

Two classes never share an index by accident: the export stops and names them. To merge classes on purpose, give
each of them the same index in the modal.

**Object number** (`instance_id`):

- **semantic classes** (one object per class however often drawn, e.g. floor or wall): 0 for every point. A class is
  semantic when its **Semantic** setting is on (on Supervisely versions that have it), else when its description
  says so in its first word after the index, for example `1 · semantic: one object per cloud`
  (`3 · instance (not semantic)` is an instance class);
- **other classes**: 1, 2, 3, … per class and point cloud, in the order the objects were created. The numbers are
  dense: removing an object renumbers the later ones of its class. `report.json` maps every number to its object id.

**Points in several objects**: the object whose figure was updated last wins, so a point repainted with another class
takes that class (editing only the object, such as its tags, changes nothing). The report counts these points.

# Notes

- Requires Supervisely 6.19.0 or later. On Supervisely Cloud the export runs on Supervisely's own agents (its image
  is private).
- A streamed cloud is read by the user who runs the export, with that user's access to the project. A read that
  fails (a dropped connection, an API restart) is retried for up to 10 minutes.
- A file is uploaded in parts while it is written and appears in Team Files only once it is complete; then every part
  of the stored file is read back and compared by its SHA-256 with what was sent. A part that fails is sent again for
  up to 10 minutes. An export that fails or is stopped leaves no file.
- **Disk.** For a streamed cloud the task keeps only an index of the objects on its disk (8 bytes a cell; the task log
  shows the size). A point cloud file (PCD, …) is downloaded and unpacked there: about four times its size. When
  the instance keeps its files in Google Cloud Storage, which does not take parts in any order, the exported file is
  written to the task's disk first (LAS and PLY are several times larger than LAZ). The export stops with a message
  that names the size when it does not fit into the free space. A Kubernetes limit on the task's disk is not visible
  to the task and is not part of that check.
- **Stop** on a Kubernetes agent cancels the export and discards what was uploaded. On a Docker agent, Stop kills the
  process at once: the parts sent so far never appear in Team Files, but the storage may keep them until it cleans up
  unfinished uploads.
- Objects saved for another version of a streamed point cloud (re-imported since) do not label it; the task log
  counts them.

## For developers

- Run locally: put `SERVER_ADDRESS` and `API_TOKEN` in `~/supervisely.env`, set `TEAM_ID`, `WORKSPACE_ID` and
  `PROJECT_ID` (or `DATASET_ID`) in `local.env`, and run `python src/main.py` from the repository root with it on
  `PYTHONPATH`. The point cloud engine (`supervisely_pointcloud`) comes from the app's image; it is not on PyPI.
- Tests: `python -m pytest tests`; the `Tests` workflow runs them on every pull request (`tests/test_export.py` runs
  only where `supervisely_pointcloud` and `laspy[lazrs]` are installed, so not there). The workflows pull requests trigger run on
  GitHub-hosted runners, and pull requests from outside contributors wait for approval.
- Every release vX.Y.Z runs on its own image, `supervisely/export-pointclouds-to-las:<SDK>-X.Y.Z`, which
  `config.json` names and the Release workflow builds from the release's commit (`docker/Dockerfile.tmpl`; the
  `Image check` workflow runs `docker/check_image.py` on every pull request). To release: set `docker_image` to the
  next version (`dev_requirements.txt` pins the SDK), merge, then publish the GitHub release `vX.Y.Z`; `Publish app to
  production` releases it to production. A branch runs on dev from its branch release; point its `config.json` at a
  test image built with `Manual Build App Image From Template` first.

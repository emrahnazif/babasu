-- babasu SQLite schema. Later schema changes are numbered migrations after this one.

-- A curated dataset (kind='dataset') or a Studio batch run (kind='batch'). Nothing is required
-- up front: dropping files makes one immediately.
CREATE TABLE dataset (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused: links never point at a newer dataset
  kind        TEXT NOT NULL DEFAULT 'dataset' CHECK (kind IN ('dataset', 'batch')),
  studio_id   TEXT,                               -- Studio app/workflow that produced a batch; NULL for datasets
  name        TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  classes     TEXT NOT NULL DEFAULT '[]',         -- JSON: preferences by class name [{"name", "prompt", "color"}], in order
  task        TEXT,                               -- datasets.TASKS; NULL: not chosen
  annotator   TEXT,                               -- an id in annotators.FINDERS; NULL: the suggested one
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;

CREATE INDEX dataset_kind ON dataset(kind, updated_at DESC, id DESC);

-- An image or video in a dataset, with its own id. Its file is stored once by content (media.path),
-- shared by every row with the same sha256; a dataset has a file at most once.
CREATE TABLE media (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  dataset_id  INTEGER NOT NULL REFERENCES dataset(id) ON DELETE CASCADE,
  sha256      TEXT NOT NULL,                      -- of the stored file; also its name on disk
  ext         TEXT NOT NULL,
  type        TEXT NOT NULL DEFAULT '',           -- MIME type (image/jpeg, video/mp4, …)
  width       INTEGER NOT NULL,
  height      INTEGER NOT NULL,
  duration    REAL,                               -- video: seconds
  frame_count INTEGER,                            -- video: frames in the file
  fps         REAL,                               -- video: original frame rate
  sample_fps  REAL,                               -- video: working sample rate
  name        TEXT NOT NULL,                      -- the file name it came with, e.g. train/0001.jpg
  split       TEXT,                               -- 'train', 'val', 'test' or NULL
  annotations TEXT NOT NULL DEFAULT '[]',         -- JSON list of datasets.Annotation
  analysed    TEXT NOT NULL DEFAULT '{}',         -- JSON: workflow id -> classes/rate already checked (runs.pending)
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  UNIQUE (dataset_id, sha256)
) STRICT;

CREATE INDEX media_name ON media(dataset_id, name, id);  -- a dataset's media in file-name order
CREATE INDEX media_sha256 ON media(sha256);              -- whether a file is still used

-- One row per annotation, measured, so filters and statistics query objects ("car 8..16 px",
-- "touching the edge") with indexes instead of scanning JSON.
-- media.annotations stays the source of truth: triggers rebuild an item's rows on every write.
CREATE TABLE annotation (
  media_id    INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  idx         INTEGER NOT NULL,                -- its position in the item's annotations list
  class       TEXT NOT NULL COLLATE NOCASE,    -- "Tomato" is "tomato", in one dataset or across all
  frame       INTEGER,                         -- video frame index; NULL on an image
  x           REAL NOT NULL,                   -- box in pixels of the original upright image
  y           REAL NOT NULL,
  w           REAL NOT NULL,
  h           REAL NOT NULL,
  edge        INTEGER NOT NULL,                -- 1 if it touches the image's edge
  area        REAL GENERATED ALWAYS AS (w * h) VIRTUAL,
  aspect      REAL GENERATED ALWAYS AS (w / nullif(h, 0)) VIRTUAL,  -- width / height
  PRIMARY KEY (media_id, idx)
) STRICT, WITHOUT ROWID;

CREATE INDEX annotation_class ON annotation(class);
CREATE INDEX annotation_frame ON annotation(media_id, frame);  -- a video's timeline

CREATE VIEW annotation_source AS
SELECT media_id, idx, class, frame, x0 AS x, y0 AS y, x1 - x0 AS w, y1 - y0 AS h,
       (x0 <= 1 OR y0 <= 1 OR x1 >= image_width - 1 OR y1 >= image_height - 1) AS edge
FROM (
  SELECT m.id AS media_id, a.key AS idx, a.value ->> 'class' AS class, a.value ->> 'frame' AS frame,
         m.width AS image_width, m.height AS image_height,
         coalesce(a.value -> 'bbox' ->> 0,
                  (SELECT min(p.value ->> 0) FROM json_each(a.value, '$.segments') p),
                  (SELECT min(k.value -> 'point' ->> 0) FROM json_each(a.value, '$.keypoints') k)) AS x0,
         coalesce(a.value -> 'bbox' ->> 1,
                  (SELECT min(p.value ->> 1) FROM json_each(a.value, '$.segments') p),
                  (SELECT min(k.value -> 'point' ->> 1) FROM json_each(a.value, '$.keypoints') k)) AS y0,
         coalesce((a.value -> 'bbox' ->> 0) + (a.value -> 'bbox' ->> 2),
                  (SELECT max(p.value ->> 0) FROM json_each(a.value, '$.segments') p),
                  (SELECT max(k.value -> 'point' ->> 0) FROM json_each(a.value, '$.keypoints') k)) AS x1,
         coalesce((a.value -> 'bbox' ->> 1) + (a.value -> 'bbox' ->> 3),
                  (SELECT max(p.value ->> 1) FROM json_each(a.value, '$.segments') p),
                  (SELECT max(k.value -> 'point' ->> 1) FROM json_each(a.value, '$.keypoints') k)) AS y1
  FROM media m, json_each(m.annotations) a
);

CREATE TRIGGER annotation_insert AFTER INSERT ON media BEGIN
  INSERT INTO annotation (media_id, idx, class, frame, x, y, w, h, edge)
  SELECT media_id, idx, class, frame, x, y, w, h, edge FROM annotation_source WHERE media_id = NEW.id;
END;

CREATE TRIGGER annotation_update AFTER UPDATE OF annotations ON media BEGIN
  DELETE FROM annotation WHERE media_id = OLD.id;
  INSERT INTO annotation (media_id, idx, class, frame, x, y, w, h, edge)
  SELECT media_id, idx, class, frame, x, y, w, h, edge FROM annotation_source WHERE media_id = NEW.id;
END;

-- Background jobs (imports, workflow runs, downloads, training…). See app/jobs.py.
CREATE TABLE job (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused: logs are named by id
  kind        TEXT NOT NULL,
  dataset_id  INTEGER REFERENCES dataset(id) ON DELETE SET NULL,
  params      TEXT NOT NULL DEFAULT '{}',          -- JSON: the job function's arguments
  status      TEXT NOT NULL DEFAULT 'queued'
              CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')),
  done        INTEGER NOT NULL DEFAULT 0,
  total       INTEGER,                             -- NULL until the job knows it
  message     TEXT NOT NULL DEFAULT '',            -- what it's doing now, e.g. the current file
  result      TEXT,                                -- JSON summary, when it finishes
  error       TEXT,
  stop_reason TEXT CHECK (stop_reason IN ('user', 'shutdown')),  -- set to ask a running job to stop
  waits_for   TEXT NOT NULL DEFAULT '[]',          -- JSON: job ids it waits for (e.g. a model's download)
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  started_at  TEXT,
  finished_at TEXT
) STRICT;

CREATE INDEX job_status ON job(status);

-- 30-day undo/redo history (app/history.py).
-- An action is one request, job, or MCP call; its entries capture every write to HISTORY_TABLES
-- and trashed files. Undo/redo form a chain keyed by (root, depth).
CREATE TABLE action (
  id      TEXT PRIMARY KEY,                                -- made when it starts (db.action)
  source  TEXT NOT NULL CHECK (source IN ('request', 'job', 'mcp', 'app')),
  label   TEXT NOT NULL,                                   -- "DELETE /api/datasets/7", the job, or MCP tool call
  root    TEXT NOT NULL,                                   -- the original action that started this undo/redo chain
  depth   INTEGER NOT NULL DEFAULT 0,                      -- 0 = do, odd = undo, even = redo
  at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;

CREATE INDEX action_at ON action(at);
CREATE INDEX action_root ON action(root, depth);

CREATE TABLE history (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,            -- order things happened in
  action_id  TEXT NOT NULL REFERENCES action(id) ON DELETE CASCADE,
  tbl        TEXT NOT NULL,                                -- table name, or 'file' for trashed workspace files
  op         TEXT NOT NULL CHECK (op IN ('insert', 'update', 'delete', 'trash', 'untrash')),
  key        TEXT NOT NULL,                                -- JSON: row primary key, or {"path"} for a file
  before     TEXT                                          -- JSON: row before update/delete, or {"trash"} for a file
) STRICT;

CREATE INDEX history_action ON history(action_id, tbl, key);
CREATE INDEX history_row ON history(tbl, key);

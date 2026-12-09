CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL,
  archived INTEGER NOT NULL DEFAULT 0);
INSERT INTO projects VALUES
  ('3f6c2a10-7b1e-4c55-9d2a-1e8b4f0a6c01', 'Website', 0),
  ('8a41d9e2-0c3f-4e7b-b6a5-2d9c7e1f3b02', 'Mobile', 0);
CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL
  REFERENCES projects(id), title TEXT NOT NULL, priority,
  labels JSON NOT NULL, created_at TEXT NOT NULL);

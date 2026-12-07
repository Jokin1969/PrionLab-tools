-- PrionRead (servido por PrionLab): una fila por tarea periódica y periodo,
-- para que los recordatorios e informes salgan una sola vez aunque haya
-- varios procesos.
CREATE TABLE IF NOT EXISTS prionread_job_runs (
    job        text NOT NULL,
    period     text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (job, period)
);

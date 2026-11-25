-- Apply before deploying the API. No foreign key: preserve identity after account deletion.
CREATE TABLE IF NOT EXISTS public.activity_logs (
    id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    actor_id text,
    actor_username text,
    actor_role text,
    attempted_username text,
    action text NOT NULL,
    method text NOT NULL,
    route text NOT NULL,
    target jsonb NOT NULL DEFAULT '{}',
    status_code integer NOT NULL CHECK (status_code BETWEEN 100 AND 599),
    outcome text NOT NULL CHECK (outcome IN ('success', 'denied', 'failure')),
    duration_ms bigint NOT NULL CHECK (duration_ms >= 0)
);
CREATE INDEX IF NOT EXISTS activity_logs_time_idx ON public.activity_logs (occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS activity_logs_actor_idx ON public.activity_logs (actor_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS activity_logs_role_idx ON public.activity_logs (actor_role, occurred_at DESC);
CREATE INDEX IF NOT EXISTS activity_logs_outcome_idx ON public.activity_logs (outcome, occurred_at DESC);
ALTER TABLE public.activity_logs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.activity_logs FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.activity_logs TO service_role;

CREATE OR REPLACE FUNCTION public.protect_activity_logs() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    RAISE EXCEPTION 'Activity logs are append-only';
END;
$$;
DROP TRIGGER IF EXISTS activity_logs_immutable ON public.activity_logs;
CREATE TRIGGER activity_logs_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
ON public.activity_logs FOR EACH STATEMENT EXECUTE FUNCTION public.protect_activity_logs();

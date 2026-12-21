-- W28: version the existing four-light policy for operational event inputs.
-- Never amend v1 thresholds or replay old registry DDL: historical decisions
-- must still resolve their original policy. The only v1 mutation is closing
-- the unmodified bootstrap row at v2's half-open effective boundary.
-- Customized/retired policies are left untouched and reported for governance;
-- they must explicitly adopt operational dimensions, never receive a fallback.
-- One existing seed function serves both backfill and the existing tenant
-- onboarding trigger. No new registry, trigger or runtime policy writer.
CREATE OR REPLACE FUNCTION workflow.seed_forecast_alert_policy(p_tenant_id UUID)
RETURNS void
LANGUAGE plpgsql
AS $seed_forecast_alert_policy$
DECLARE
    v_boundary CONSTANT timestamptz := '2026-12-21 00:00:00+00';
    v_v1_parameters CONSTANT jsonb := '{
        "thresholds": [
            {"level": "RED", "input": "sitescore_gap_ratio", "op": "<=", "value": -0.35},
            {"level": "ORANGE", "input": "sitescore_gap_ratio", "op": "<=", "value": -0.20},
            {"level": "YELLOW", "input": "sitescore_gap_ratio", "op": "<=", "value": -0.10}
        ],
        "data_quality_guard": {"max_staleness_days": 2, "on_violation": "SUPPRESS_HIGH_CONFIDENCE"}
    }'::jsonb;
    v_dimensions CONSTANT jsonb := '{
        "revenue": {
            "unit": "TWD", "window": "7d_trailing", "max_staleness_days": 2,
            "thresholds": [
                {"level": "RED", "op": "<=", "value": -0.35},
                {"level": "ORANGE", "op": "<=", "value": -0.20},
                {"level": "YELLOW", "op": "<=", "value": -0.10}
            ]
        },
        "unit_cost": {
            "unit": "TWD/unit", "window": "rolling_7d", "max_staleness_days": 2,
            "thresholds": [
                {"level": "RED", "op": ">=", "value": 0.35},
                {"level": "ORANGE", "op": ">=", "value": 0.20},
                {"level": "YELLOW", "op": ">=", "value": 0.10}
            ]
        },
        "cs_topic": {
            "unit": "ratio", "window": "rolling_7d", "max_staleness_days": 2,
            "thresholds": [
                {"level": "RED", "op": ">=", "value": 0.10},
                {"level": "ORANGE", "op": ">=", "value": 0.06},
                {"level": "YELLOW", "op": ">=", "value": 0.03}
            ]
        },
        "equipment_downtime": {
            "unit": "ratio", "window": "rolling_24h", "max_staleness_days": 1,
            "thresholds": [
                {"level": "RED", "op": ">=", "value": 0.20},
                {"level": "ORANGE", "op": ">=", "value": 0.12},
                {"level": "YELLOW", "op": ">=", "value": 0.05}
            ]
        }
    }'::jsonb;
    v_current workflow.decision_policies%ROWTYPE;
BEGIN
    -- Serialize onboarding/backfill calls for this tenant, including the case
    -- where no policy row exists yet. Tenant FK/rollback boundaries stay intact.
    PERFORM 1 FROM core.tenants WHERE tenant_id = p_tenant_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Unknown forecast policy tenant %', p_tenant_id;
    END IF;

    SELECT * INTO v_current FROM workflow.decision_policies
    WHERE tenant_id = p_tenant_id AND policy_id = 'four-light-policy'
      AND effective_to IS NULL
    FOR UPDATE;

    IF FOUND THEN
        IF v_current.policy_label = 'four-light-policy-v2' THEN
            RETURN;
        END IF;
        IF v_current.policy_version_id <> 'four-light-policy-v1:' || p_tenant_id::text
           OR v_current.policy_kind <> 'forecast_alert'
           OR v_current.policy_version <> '1.0.0'
           OR v_current.effective_from <> '2026-09-01 00:00:00+00'::timestamptz
           OR v_current.parameters <> v_v1_parameters
           OR v_current.declared_inputs <> ARRAY['sitescore_gap_ratio']::text[]
           OR v_current.owner_role <> 'ops'
           OR v_current.approved_by <> 'architecture_owner'
           OR v_current.approved_at <> '2026-09-01 00:00:00+00'::timestamptz
           OR v_current.input_contract <> 'ForecastOutput'
           OR v_current.output_contract <> 'Alert'
           OR v_current.change_reason <> '機制導入，門檻沿用常數，納入資料品質守衛'
           OR v_current.rollback_policy_version IS DISTINCT FROM
                'four-light-policy-0.0.0-retrofit:' || p_tenant_id::text
           OR EXISTS (
                SELECT 1 FROM workflow.decision_policies
                WHERE policy_version_id = 'four-light-policy-v2:' || p_tenant_id::text
           ) THEN
            RAISE NOTICE 'W28: tenant % retains customized forecast policy %',
                p_tenant_id, v_current.policy_version_id;
            RETURN;
        END IF;
        UPDATE workflow.decision_policies SET effective_to = v_boundary
        WHERE policy_version_id = v_current.policy_version_id;
    ELSIF EXISTS (
        SELECT 1 FROM workflow.decision_policies
        WHERE tenant_id = p_tenant_id AND policy_id = 'four-light-policy'
    ) THEN
        -- A deliberately retired policy is not an invitation to reactivate it.
        RAISE NOTICE 'W28: tenant % retains retired forecast policies', p_tenant_id;
        RETURN;
    END IF;

    -- A new tenant gets the same historical windows as an upgraded tenant.
    -- Existing historical rows are never rewritten by onboarding or replay.
    INSERT INTO workflow.decision_policies (
        policy_version_id, policy_label, policy_id, policy_version, policy_kind,
        tenant_id, effective_from, effective_to, owner_role, approved_by, approved_at,
        input_contract, output_contract, change_reason, rollback_policy_version,
        parameters, declared_inputs
    ) VALUES (
        'four-light-policy-0.0.0-retrofit:' || p_tenant_id::text,
        'four-light-policy-0.0.0-retrofit', 'four-light-policy', '0.0.0-retrofit', 'forecast_alert',
        p_tenant_id, '2020-01-01 00:00:00+00', '2026-09-01 00:00:00+00',
        'system', 'system_bootstrap', '2026-09-01 00:00:00+00',
        'ForecastOutput', 'Alert', '歷史警示回填佔位，記錄機制導入前判定', NULL,
        v_v1_parameters - 'data_quality_guard', ARRAY['sitescore_gap_ratio']
    ) ON CONFLICT (policy_version_id) DO NOTHING;

    INSERT INTO workflow.decision_policies (
        policy_version_id, policy_label, policy_id, policy_version, policy_kind,
        tenant_id, effective_from, effective_to, owner_role, approved_by, approved_at,
        input_contract, output_contract, change_reason, rollback_policy_version,
        parameters, declared_inputs
    ) VALUES (
        'four-light-policy-v1:' || p_tenant_id::text,
        'four-light-policy-v1', 'four-light-policy', '1.0.0', 'forecast_alert',
        p_tenant_id, '2026-09-01 00:00:00+00', v_boundary,
        'ops', 'architecture_owner', '2026-09-01 00:00:00+00',
        'ForecastOutput', 'Alert', '機制導入，門檻沿用常數，納入資料品質守衛',
        'four-light-policy-0.0.0-retrofit:' || p_tenant_id::text,
        v_v1_parameters, ARRAY['sitescore_gap_ratio']
    ) ON CONFLICT (policy_version_id) DO NOTHING;

    INSERT INTO workflow.decision_policies (
        policy_version_id, policy_label, policy_id, policy_version, policy_kind,
        tenant_id, effective_from, effective_to, owner_role, approved_by, approved_at,
        input_contract, output_contract, change_reason, rollback_policy_version,
        parameters, declared_inputs
    ) VALUES (
        'four-light-policy-v2:' || p_tenant_id::text,
        'four-light-policy-v2', 'four-light-policy', '2.0.0', 'forecast_alert',
        p_tenant_id, v_boundary, NULL,
        'ops', 'system_bootstrap', v_boundary,
        'ForecastOutput', 'Alert',
        'W28 operational event dimensions; simulated engineering thresholds, not trained model accuracy',
        'four-light-policy-v1:' || p_tenant_id::text,
        v_v1_parameters || jsonb_build_object('operational_dimensions', v_dimensions),
        ARRAY['sitescore_gap_ratio', 'unit_cost', 'cs_topic', 'equipment_downtime']
    );
END;
$seed_forecast_alert_policy$;

SELECT workflow.seed_forecast_alert_policy(t.tenant_id) FROM core.tenants t;

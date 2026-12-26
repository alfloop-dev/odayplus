/**
 * User & Role Management Controller UI Component (UX-SCR-ADMIN-001 / FR-OPS-003).
 *
 * Self-service user role assignment, scope dimensions (Tenant, Brand, Region, Store),
 * status toggle, and audit trail visualization for ODP-CAP-USER-ROLE-UI-001.
 */

import React, { useCallback, useEffect, useRef, useState } from "react";
import styles from "./governance.module.css";
import { OperatorDataUnavailableGate } from "./OperatorDataUnavailableGate";
import {
  operatorFixturesAllowed,
  toUnavailableOperatorStatus,
  type OperatorDataAvailability,
} from "./operatorDataMode";
import { operatorSecurityHeaders } from "./operatorSecurityHeaders";

export type UserScope = {
  tenant_id: string;
  brand_ids: string[];
  region_ids: string[];
  store_ids: string[];
  clearance: string;
};

export type UserRecord = {
  subject_id: string;
  username?: string;
  email?: string;
  name?: string;
  roles: string[];
  scope: UserScope;
  attributes?: Record<string, any>;
  status: "active" | "disabled" | string;
  updated_at?: string;
  updated_by?: string;
  notes?: string;
};

export type UserRoleAuditRecord = {
  event_id?: string;
  event_type: string;
  action: string;
  actor: string;
  resource: string;
  timestamp: string;
  detail?: Record<string, any>;
  metadata?: Record<string, any>;
  correlation_id?: string;
};

export type RoleDefinition = {
  role_id: string;
  label: string;
  description: string;
};

const DEFAULT_CANONICAL_ROLES: RoleDefinition[] = [
  { role_id: "platform_admin", label: "平台維運管理員", description: "系統設定與 Feature Flag 控制" },
  { role_id: "architecture_owner", label: "架構負責人", description: "系統與 API 架構設計" },
  { role_id: "data_owner", label: "資料負責人", description: "資料整合與品質控管" },
  { role_id: "model_owner", label: "模型負責人", description: "ML 模型生命週期與發布" },
  { role_id: "release_owner", label: "發布負責人", description: "模型發布與 Canary 治理" },
  { role_id: "expansion_user", label: "展店經理", description: "HeatZone、候選點與點位提案" },
  { role_id: "site_reviewer", label: "選址審核員", description: "SiteScore 評估與選址決策核決" },
  { role_id: "operations_manager", label: "營運主管", description: "全域監控、跨域指派與核准" },
  { role_id: "regional_supervisor", label: "區域督導", description: "區域門市與處置執行" },
  { role_id: "pricing_manager", label: "定價經理", description: "PriceOps 建議與定價變更" },
  { role_id: "marketing_manager", label: "行銷經理", description: "AdLift 活動與分群策略" },
  { role_id: "finance_legal", label: "法務與財務", description: "AVM 估價與合約審查" },
  { role_id: "compliance_officer", label: "合規官", description: "隱私、WORM 簽章與合規處置" },
  { role_id: "records_manager", label: "紀錄管理員", description: "稽核紀錄與歷史保留" },
  { role_id: "retention_manager", label: "保留管理員", description: "資料保留與刪除策略" },
  { role_id: "executive", label: "高階主管", description: "NetPlan 策略與高風險決策核准" },
  { role_id: "franchisee", label: "加盟商", description: "加盟單店營運與閱讀導覽" },
  { role_id: "auditor", label: "PM / 稽核員", description: "模型、決策追蹤與稽核線索" },
];

export type UserRoleManagementControllerProps = {
  currentRoleId?: string;
  headingLevel?: 1 | 2 | 3;
  onUserRoleChange?: (user: UserRecord) => void;
};

export function UserRoleManagementController({
  currentRoleId = "platform-admin",
  headingLevel = 1,
  onUserRoleChange,
}: UserRoleManagementControllerProps) {
  const fixturesAllowed = operatorFixturesAllowed();
  const [users, setUsers] = useState<UserRecord[]>([]);
  const [rolesList, setRolesList] = useState<RoleDefinition[]>(DEFAULT_CANONICAL_ROLES);
  const [auditLogs, setAuditLogs] = useState<UserRoleAuditRecord[]>([]);
  const [apiLoadState, setApiLoadState] = useState<OperatorDataAvailability>(
    fixturesAllowed ? "fixture" : "loading",
  );
  const [apiLoadError, setApiLoadError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [selectedUser, setSelectedUser] = useState<UserRecord | null>(null);
  const [isEditModalOpen, setIsEditModalOpen] = useState<boolean>(false);
  const [toastMessage, setToastMessage] = useState<string | null>(null);
  const [invitedCredentials, setInvitedCredentials] = useState<{ username: string; token: string; invitationId: string; expiresAt: string } | null>(null);
  const [copiedPassword, setCopiedPassword] = useState<boolean>(false);
  const [isCopyingPassword, setIsCopyingPassword] = useState(false);
  const [copyPasswordError, setCopyPasswordError] = useState<string | null>(null);
  const copyAttempt = useRef(0);

  // Edit Form State
  const [isNewUser, setIsNewUser] = useState<boolean>(false);
  const [editSubjectId, setEditSubjectId] = useState<string>("");
  const [editName, setEditName] = useState<string>("");
  const [editEmail, setEditEmail] = useState<string>("");
  const [editRoles, setEditRoles] = useState<string[]>([]);
  const [editTenantId, setEditTenantId] = useState<string>("tenant-default");
  const [editBrands, setEditBrands] = useState<string>("");
  const [editRegions, setEditRegions] = useState<string>("");
  const [editStores, setEditStores] = useState<string>("");
  const [editClearance, setEditClearance] = useState<string>("CONFIDENTIAL");
  const [editAttributes, setEditAttributes] = useState<Record<string, any> | undefined>(undefined);
  const [editReason, setEditReason] = useState<string>("");
  const [isSubmitting, setIsSubmitting] = useState<boolean>(false);

  const showToast = useCallback((msg: string) => {
    setToastMessage(msg);
    setTimeout(() => setToastMessage(null), 4000);
  }, []);

  const fetchRoles = useCallback(async () => {
    try {
      const res = await fetch("/api/v1/operator/users/roles", {
        headers: operatorSecurityHeaders(currentRoleId),
      });
      if (res.ok) {
        const data = await res.json();
        if (data.roles && Array.isArray(data.roles)) {
          setRolesList(data.roles);
        }
      }
    } catch {
      // Keep default canonical roles list
    }
  }, [currentRoleId]);

  const fetchUsers = useCallback(async () => {
    if (!fixturesAllowed) setApiLoadState("loading");
    setApiLoadError(null);
    try {
      const res = await fetch("/api/v1/operator/users", {
        headers: operatorSecurityHeaders(currentRoleId),
      });
      if (res.ok) {
        const data = await res.json();
        if (data.users && Array.isArray(data.users)) {
          setUsers(data.users);
          setApiLoadState("ready");
          return;
        }
      }
      if (!fixturesAllowed) {
        setApiLoadState("error");
        setApiLoadError(`User Role API 返回錯誤 (${res.status} ${res.statusText})`);
      }
    } catch (err: any) {
      if (!fixturesAllowed) {
        setApiLoadState("error");
        setApiLoadError(`無法連線至 User Role API: ${err.message || err}`);
      }
    }
  }, [currentRoleId, fixturesAllowed]);

  const fetchAuditLogs = useCallback(async () => {
    try {
      const res = await fetch("/api/v1/operator/users/audit-trail", {
        headers: operatorSecurityHeaders(currentRoleId),
      });
      if (res.ok) {
        const data = await res.json();
        if (data.events && Array.isArray(data.events)) {
          setAuditLogs(data.events);
        }
      }
    } catch {
      // Ignored
    }
  }, [currentRoleId]);

  const loadData = useCallback(() => {
    fetchRoles();
    fetchUsers();
    fetchAuditLogs();
  }, [fetchRoles, fetchUsers, fetchAuditLogs]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  useEffect(() => () => { copyAttempt.current += 1; }, []);

  if (!fixturesAllowed && apiLoadState !== "ready") {
    return (
      <OperatorDataUnavailableGate
        detail={apiLoadError}
        headingLevel={headingLevel}
        onRetry={loadData}
        status={toUnavailableOperatorStatus(apiLoadState)}
      />
    );
  }

  const handleOpenEdit = (user: UserRecord, isNew: boolean = false) => {
    setSelectedUser(user);
    setIsNewUser(isNew);
    setEditSubjectId(user.subject_id || "");
    setEditName(user.name || "");
    setEditEmail(user.email || "");
    copyAttempt.current += 1;
    setCopiedPassword(false);
    setIsCopyingPassword(false);
    setCopyPasswordError(null);
    setEditRoles(user.roles || []);
    setEditTenantId(user.scope?.tenant_id || "tenant-default");
    setEditBrands((user.scope?.brand_ids || []).join(", "));
    setEditRegions((user.scope?.region_ids || []).join(", "));
    setEditStores((user.scope?.store_ids || []).join(", "));
    setEditClearance(user.scope?.clearance || "CONFIDENTIAL");
    setEditAttributes(user.attributes);
    setEditReason("");
    setIsEditModalOpen(true);
  };

  const handleToggleRole = (roleId: string) => {
    setEditRoles((prev) =>
      prev.includes(roleId) ? prev.filter((r) => r !== roleId) : [...prev, roleId]
    );
  };

  const handleSaveUser = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedUser) return;
    const targetSubjectId = (isNewUser ? editSubjectId : selectedUser.subject_id).trim();
    if (!targetSubjectId) {
      showToast("錯誤：使用者 ID 不能為空");
      return;
    }
    if (editRoles.length === 0) {
      showToast("錯誤：至少需要指定一個角色權限");
      return;
    }

    setIsSubmitting(true);
    const parsedBrands = editBrands.split(",").map((s) => s.trim()).filter(Boolean);
    const parsedRegions = editRegions.split(",").map((s) => s.trim()).filter(Boolean);
    const parsedStores = editStores.split(",").map((s) => s.trim()).filter(Boolean);

    try {
      if (isNewUser) {
        const invitePayload = {
          username: targetSubjectId,
          email: editEmail.trim(),
          name: editName.trim(),
          roles: editRoles,
          scope: {
            tenant_id: editTenantId,
            brand_ids: parsedBrands,
            region_ids: parsedRegions,
            store_ids: parsedStores,
            clearance: editClearance,
          },
          reason: editReason || "管理員建立營運帳號（邀請流程）",
        };

        const res = await fetch("/api/v1/operator/users/invite", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...operatorSecurityHeaders(currentRoleId),
          },
          body: JSON.stringify(invitePayload),
        });

        if (res.ok) {
          const data = await res.json();
          if (data.status !== "invited" || typeof data.token !== "string" ||
              !/^[A-Za-z0-9_-]{43}$/.test(data.token) || typeof data.invitation_id !== "string" ||
              typeof data.expires_at !== "string") {
            showToast("邀請回應無效，請查核稽核紀錄；不要重複送出。");
            return;
          }
          // Issuance creates no account. Never manufacture an active user row
          // or report a role change before the recipient accepts the capability.
          setInvitedCredentials({ username: targetSubjectId, token: data.token,
            invitationId: data.invitation_id, expiresAt: data.expires_at });
          // Issuance adds no account row. Refresh only after handoff closes:
          // the production loading/error gate must not hide this sole token.
          setIsEditModalOpen(false);
          showToast(`已邀請 ${targetSubjectId}；接受邀請後才建立帳號，首次登入需改密碼`);
        } else {
          const errorData = await res.json().catch(() => ({}));
          showToast(`邀請失敗：${errorData.error?.code || "INVITATION_UNAVAILABLE"}`);
        }
      } else {
        const payload = {
          subjectId: targetSubjectId,
          email: editEmail.trim() || undefined,
          name: editName.trim() || undefined,
          roles: editRoles,
          scope: {
            ...(selectedUser?.scope || {}),
            tenant_id: editTenantId,
            brand_ids: parsedBrands,
            region_ids: parsedRegions,
            store_ids: parsedStores,
            clearance: editClearance,
          },
          attributes: editAttributes,
          status: selectedUser.status || "active",
          reason: editReason || "角色權限異動與 Scope 調整",
        };

        const res = await fetch("/api/v1/operator/users", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...operatorSecurityHeaders(currentRoleId),
          },
          body: JSON.stringify(payload),
        });

        if (res.ok) {
          const data = await res.json();
          const updatedUser: UserRecord = data.user || {
            subject_id: targetSubjectId,
            name: editName.trim() || targetSubjectId,
            email: editEmail.trim(),
            roles: editRoles,
            scope: {
              tenant_id: editTenantId,
              brand_ids: parsedBrands,
              region_ids: parsedRegions,
              store_ids: parsedStores,
              clearance: editClearance,
            },
            attributes: editAttributes,
            status: selectedUser.status || "active",
          };
          setUsers((prev) => {
            const exists = prev.some((u) => u.subject_id === updatedUser.subject_id);
            if (exists) {
              return prev.map((u) => (u.subject_id === updatedUser.subject_id ? updatedUser : u));
            }
            return [updatedUser, ...prev];
          });
          fetchUsers();
          showToast(`已成功更新 ${updatedUser.name || updatedUser.subject_id} 的角色權限，已寫入 Audit Trail`);
          if (onUserRoleChange) onUserRoleChange(updatedUser);
          setIsEditModalOpen(false);
        } else {
          const errorData = await res.json().catch(() => ({}));
          showToast(`儲存失敗：${errorData.detail || res.statusText}`);
        }
      }
    } catch (err: any) {
      showToast(`儲存失敗：無法連線至 API (${err.message || err})`);
    } finally {
      setIsSubmitting(false);
      fetchAuditLogs();
    }
  };

  const handleToggleUserStatus = async (user: UserRecord) => {
    const newStatus = user.status === "active" ? "disabled" : "active";
    try {
      const res = await fetch(`/api/v1/operator/users/${user.subject_id}/status`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...operatorSecurityHeaders(currentRoleId),
        },
        body: JSON.stringify({
          status: newStatus,
          reason: `切換帳號狀態為 ${newStatus}`,
        }),
      });

      if (res.ok) {
        const data = await res.json();
        const targetUser = data.user || { ...user, status: newStatus };
        setUsers((prev) =>
          prev.map((u) => (u.subject_id === user.subject_id ? targetUser : u))
        );
        showToast(`已切換帳號 ${user.subject_id} 狀態為：${newStatus}`);
      } else {
        const errorData = await res.json().catch(() => ({}));
        showToast(`狀態切換失敗：${errorData.detail || res.statusText}`);
      }
    } catch (err: any) {
      showToast(`狀態切換失敗：無法連線至 API (${err.message || err})`);
    }
  };

  const filteredUsers = users.filter((u) => {
    const q = searchQuery.toLowerCase().trim();
    if (!q) return true;
    return (
      u.subject_id.toLowerCase().includes(q) ||
      (u.name && u.name.toLowerCase().includes(q)) ||
      (u.email && u.email.toLowerCase().includes(q)) ||
      u.roles.some((r) => r.toLowerCase().includes(q))
    );
  });

  const getRoleLabel = (roleId: string): string => {
    const found = rolesList.find((r) => r.role_id === roleId);
    return found ? found.label : roleId;
  };

  const SectionHeading = headingLevel === 2 ? "h2" : "h3";

  return (
    <div className={styles.workspace} data-testid="user-role-management-controller">
      {/* Top Banner / Summary */}
      <div className={styles.viewHeader}>
        <div>
          <SectionHeading>User & Role 自助管理與異動稽核</SectionHeading>
          <p>
            依 Tenant / Brand / Region / Store / Clearance 等 Scope 控制存取權限，所有異動即時紀錄 Audit Trail
          </p>
        </div>
        <span style={{ fontSize: "12px", color: "#5a6478" }}>
          {users.length} 位使用者 · {users.filter((u) => u.status === "active").length} 位啟用中
        </span>
      </div>

      {/* Filter Bar */}
      <div style={{ display: "flex", gap: "10px", alignItems: "center", marginBottom: "12px" }}>
        <input
          type="text"
          aria-label="搜尋使用者 ID、姓名、Email 或角色"
          placeholder="搜尋使用者 ID、姓名、Email 或角色..."
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
          style={{
            flex: 1,
            padding: "8px 12px",
            borderRadius: "6px",
            border: "1px solid #d6dce8",
            fontSize: "13px",
          }}
          data-testid="user-search-input"
        />
        <button
          type="button"
          onClick={() => {
            handleOpenEdit(
              {
                subject_id: "",
                name: "",
                email: "",
                roles: ["operations_manager"],
                scope: {
                  tenant_id: "tenant-default",
                  brand_ids: [],
                  region_ids: [],
                  store_ids: [],
                  clearance: "CONFIDENTIAL",
                },
                status: "active",
              },
              true
            );
          }}
          style={{
            padding: "8px 14px",
            borderRadius: "6px",
            background: "#2563eb",
            color: "#ffffff",
            border: "none",
            fontSize: "13px",
            fontWeight: 600,
            cursor: "pointer",
          }}
          data-testid="add-user-button"
        >
          + 新增使用者角色
        </button>
      </div>

      {/* Users Table */}
      <div aria-label="使用者與角色清單" className={styles.statusCard} role="region" style={{ overflowX: "auto" }} tabIndex={0}>
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "13px" }}>
          <thead>
            <tr style={{ background: "#f8fafc", borderBottom: "1px solid #e2e8f0", textAlign: "left" }}>
              <th style={{ padding: "10px 12px" }}>使用者 ID / 姓名</th>
              <th style={{ padding: "10px 12px" }}>指派角色 (Roles)</th>
              <th style={{ padding: "10px 12px" }}>資料存取 Scope (ABAC)</th>
              <th style={{ padding: "10px 12px" }}>狀態</th>
              <th style={{ padding: "10px 12px", textAlign: "right" }}>操作</th>
            </tr>
          </thead>
          <tbody>
            {filteredUsers.map((user) => (
              <tr key={user.subject_id} style={{ borderBottom: "1px solid #edf2f7" }} data-testid={`user-row-${user.subject_id}`}>
                <td style={{ padding: "10px 12px" }}>
                  <div style={{ fontWeight: 600, color: "#1e293b" }}>{user.name || user.subject_id}</div>
                  <div style={{ fontSize: "11px", color: "#475569" }}>{user.subject_id} · {user.email || "N/A"}</div>
                </td>
                <td style={{ padding: "10px 12px" }}>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "4px" }}>
                    {user.roles.map((r) => (
                      <span
                        key={r}
                        style={{
                          background: "#eff6ff",
                          color: "#1d4ed8",
                          border: "1px solid #bfdbfe",
                          padding: "2px 8px",
                          borderRadius: "12px",
                          fontSize: "11px",
                          fontWeight: 600,
                        }}
                      >
                        {getRoleLabel(r)}
                      </span>
                    ))}
                  </div>
                </td>
                <td style={{ padding: "10px 12px" }}>
                  <div style={{ fontSize: "12px", color: "#475569" }}>
                    <span>租戶: <b>{user.scope?.tenant_id || "default"}</b></span>
                    {user.scope?.brand_ids?.length ? (
                      <span> · 品牌: {user.scope.brand_ids.join(", ")}</span>
                    ) : null}
                    {user.scope?.region_ids?.length ? (
                      <span> · 區域: {user.scope.region_ids.join(", ")}</span>
                    ) : null}
                    <span style={{ display: "block", fontSize: "11px", color: "#475569" }}>
                      Clearance: {user.scope?.clearance || "CONFIDENTIAL"}
                    </span>
                  </div>
                </td>
                <td style={{ padding: "10px 12px" }}>
                  <span
                    style={{
                      background: user.status === "active" ? "#dcfce7" : "#fee2e2",
                      color: user.status === "active" ? "#166534" : "#991b1b",
                      padding: "3px 8px",
                      borderRadius: "10px",
                      fontSize: "11px",
                      fontWeight: 600,
                    }}
                  >
                    {user.status === "active" ? "啟用中" : "已停用"}
                  </span>
                </td>
                <td style={{ padding: "10px 12px", textAlign: "right" }}>
                  <div style={{ display: "flex", gap: "6px", justifyContent: "flex-end" }}>
                    <button
                      type="button"
                      onClick={() => handleOpenEdit(user)}
                      style={{
                        padding: "4px 10px",
                        borderRadius: "4px",
                        background: "#f1f5f9",
                        border: "1px solid #cbd5e1",
                        fontSize: "12px",
                        cursor: "pointer",
                      }}
                      data-testid={`edit-user-${user.subject_id}`}
                    >
                      編輯權限
                    </button>
                    <button
                      type="button"
                      onClick={() => handleToggleUserStatus(user)}
                      style={{
                        padding: "4px 10px",
                        borderRadius: "4px",
                        background: user.status === "active" ? "#fef2f2" : "#f0fdf4",
                        color: user.status === "active" ? "#b91c1c" : "#15803d",
                        border: `1px solid ${user.status === "active" ? "#fca5a5" : "#86efac"}`,
                        fontSize: "12px",
                        cursor: "pointer",
                      }}
                    >
                      {user.status === "active" ? "停用" : "啟用"}
                    </button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Audit Trail Section */}
      <div className={styles.statusCard} style={{ marginTop: "16px" }}>
        <div className={styles.statusCardTitle}>使用者與角色權限異動稽核紀錄 (Audit Trail)</div>
        <div style={{ display: "flex", flexDirection: "column", gap: "8px", marginTop: "8px" }}>
          {auditLogs.length === 0 ? (
            <div style={{ fontSize: "12px", color: "#475569", fontStyle: "italic" }}>
              尚無異動紀錄，對使用者角色的調整將在此處呈現不可篡改的稽核軌跡。
            </div>
          ) : (
            auditLogs.map((log, idx) => (
              <div
                key={log.event_id || `${log.correlation_id || "no-cid"}:${log.timestamp}:${idx}`}
                style={{
                  display: "flex",
                  flexDirection: "column",
                  padding: "8px 12px",
                  background: "#f8fafc",
                  borderRadius: "6px",
                  borderLeft: "4px solid #3b82f6",
                  fontSize: "12px",
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", fontWeight: 600 }}>
                  <span>{log.action} · {log.resource}</span>
                  <span style={{ color: "#475569", fontWeight: 400 }}>{log.timestamp}</span>
                </div>
                <div style={{ color: "#475569", marginTop: "2px" }}>
                  操作者: <b>{log.actor}</b> · Correlation ID: {log.correlation_id || "N/A"}
                </div>
                {log.detail?.reason || log.metadata?.reason ? (
                  <div style={{ color: "#0f172a", marginTop: "2px", fontStyle: "italic" }}>
                    原因: {log.detail?.reason || log.metadata?.reason}
                  </div>
                ) : null}
              </div>
            ))
          )}
        </div>
      </div>

      {/* Edit Role & Scope Modal */}
      {isEditModalOpen && selectedUser ? (
        <div
          style={{
            position: "fixed",
            top: 0,
            left: 0,
            right: 0,
            bottom: 0,
            background: "rgba(15, 23, 42, 0.5)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 1000,
          }}
          data-testid="edit-role-modal"
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="edit-role-modal-title"
            style={{
              background: "#ffffff",
              borderRadius: "8px",
              width: "560px",
              maxWidth: "90%",
              padding: "20px",
              boxShadow: "0 20px 25px -5px rgba(0, 0, 0, 0.1)",
              maxHeight: "90vh",
              overflowY: "auto",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "14px" }}>
              <h3 id="edit-role-modal-title" style={{ margin: 0, fontSize: "16px", color: "#0f172a" }}>
                {isNewUser
                  ? "新增使用者角色"
                  : `編輯使用者權限：${selectedUser.name || selectedUser.subject_id}`}
              </h3>
              <button
                type="button"
                aria-label="關閉"
                onClick={() => setIsEditModalOpen(false)}
                style={{ background: "none", border: "none", fontSize: "18px", cursor: "pointer", color: "#475569" }}
              >
                ✕
              </button>
            </div>

            <form onSubmit={handleSaveUser}>
              {/* User Principal Details */}
              <div style={{ marginBottom: "14px" }}>
                <div style={{ display: "block", fontWeight: 600, fontSize: "13px", marginBottom: "6px" }}>
                  使用者帳號資訊 (Principal Details)
                </div>
                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 140px), 1fr))", gap: "10px" }}>
                  <div>
                    <label htmlFor="user-role-subject-id" style={{ fontSize: "11px", color: "#475569" }}>{isNewUser ? "登入名稱 (Username)" : "使用者 ID (Subject ID)"}</label>
                    <input
                      id="user-role-subject-id"
                      type="text"
                      value={editSubjectId}
                      onChange={(e) => setEditSubjectId(e.target.value)}
                      disabled={!isNewUser}
                      placeholder="e.g. user-123"
                      style={{
                        width: "100%",
                        padding: "6px",
                        fontSize: "12px",
                        borderRadius: "4px",
                        border: "1px solid #cbd5e1",
                        backgroundColor: !isNewUser ? "#f1f5f9" : "#ffffff",
                      }}
                      data-testid="edit-subject-id-input"
                      required
                    />
                  </div>
                  <div>
                    <label htmlFor="user-role-name" style={{ fontSize: "11px", color: "#475569" }}>姓名 (Name)</label>
                    <input
                      id="user-role-name"
                      type="text"
                      value={editName}
                      onChange={(e) => setEditName(e.target.value)}
                      placeholder="e.g. 張營運"
                      style={{ width: "100%", padding: "6px", fontSize: "12px", borderRadius: "4px", border: "1px solid #cbd5e1" }}
                      data-testid="edit-name-input"
                    />
                  </div>
                  <div>
                    <label htmlFor="user-role-email" style={{ fontSize: "11px", color: "#475569" }}>Email</label>
                    <input
                      id="user-role-email"
                      type="email"
                      value={editEmail}
                      onChange={(e) => setEditEmail(e.target.value)}
                      placeholder="e.g. user@odayplus.com"
                      style={{ width: "100%", padding: "6px", fontSize: "12px", borderRadius: "4px", border: "1px solid #cbd5e1" }}
                      data-testid="edit-email-input"
                    />
                  </div>
                </div>
              </div>
              {/* Role Selection Checkboxes */}
              <div style={{ marginBottom: "14px" }}>
                <div style={{ display: "block", fontWeight: 600, fontSize: "13px", marginBottom: "6px" }}>
                  指派系統角色 (Canonical Roles)
                </div>
                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 200px), 1fr))", gap: "8px" }}>
                  {rolesList.map((role) => (
                    <label
                      key={role.role_id}
                      style={{
                        display: "flex",
                        alignItems: "flex-start",
                        gap: "6px",
                        fontSize: "12px",
                        padding: "6px 8px",
                        background: editRoles.includes(role.role_id) ? "#f0f9ff" : "#f8fafc",
                        border: `1px solid ${editRoles.includes(role.role_id) ? "#0284c7" : "#e2e8f0"}`,
                        borderRadius: "6px",
                        cursor: "pointer",
                      }}
                    >
                      <input
                        type="checkbox"
                        checked={editRoles.includes(role.role_id)}
                        onChange={() => handleToggleRole(role.role_id)}
                        style={{ marginTop: "2px" }}
                      />
                      <div>
                        <div style={{ fontWeight: 600, color: "#1e293b" }}>{role.label}</div>
                        <div style={{ fontSize: "10.5px", color: "#475569" }}>{role.description}</div>
                      </div>
                    </label>
                  ))}
                </div>
              </div>

              {/* Scope Axes */}
              <div style={{ marginBottom: "14px" }}>
                <div style={{ display: "block", fontWeight: 600, fontSize: "13px", marginBottom: "6px" }}>
                  資料層級與存取範圍 (Scope Axes)
                </div>
                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 200px), 1fr))", gap: "10px" }}>
                  <div>
                    <label htmlFor="user-role-tenant-id" style={{ fontSize: "11px", color: "#475569" }}>Tenant ID</label>
                    <input
                      id="user-role-tenant-id"
                      type="text"
                      value={editTenantId}
                      onChange={(e) => setEditTenantId(e.target.value)}
                      style={{ width: "100%", padding: "6px", fontSize: "12px", borderRadius: "4px", border: "1px solid #cbd5e1" }}
                    />
                  </div>
                  <div>
                    <label htmlFor="user-role-clearance" style={{ fontSize: "11px", color: "#475569" }}>Clearance Level</label>
                    <select
                      id="user-role-clearance"
                      value={editClearance}
                      onChange={(e) => setEditClearance(e.target.value)}
                      style={{ width: "100%", padding: "6px", fontSize: "12px", borderRadius: "4px", border: "1px solid #cbd5e1" }}
                    >
                      <option value="PUBLIC">PUBLIC</option>
                      <option value="INTERNAL">INTERNAL</option>
                      <option value="CONFIDENTIAL">CONFIDENTIAL</option>
                      <option value="RESTRICTED">RESTRICTED</option>
                      <option value="HIGHLY_RESTRICTED">HIGHLY_RESTRICTED</option>
                    </select>
                  </div>
                  <div>
                    <label htmlFor="user-role-brands" style={{ fontSize: "11px", color: "#475569" }}>Brand IDs (逗號分隔)</label>
                    <input
                      id="user-role-brands"
                      type="text"
                      placeholder="e.g. brand-a, brand-b"
                      value={editBrands}
                      onChange={(e) => setEditBrands(e.target.value)}
                      style={{ width: "100%", padding: "6px", fontSize: "12px", borderRadius: "4px", border: "1px solid #cbd5e1" }}
                    />
                  </div>
                  <div>
                    <label htmlFor="user-role-regions" style={{ fontSize: "11px", color: "#475569" }}>Region IDs (逗號分隔)</label>
                    <input
                      id="user-role-regions"
                      type="text"
                      placeholder="e.g. region-north, region-south"
                      value={editRegions}
                      onChange={(e) => setEditRegions(e.target.value)}
                      style={{ width: "100%", padding: "6px", fontSize: "12px", borderRadius: "4px", border: "1px solid #cbd5e1" }}
                    />
                  </div>
                </div>
              </div>

              {/* Reason for Audit Log */}
              <div style={{ marginBottom: "16px" }}>
                <label htmlFor="user-role-audit-reason" style={{ display: "block", fontWeight: 600, fontSize: "13px", marginBottom: "4px" }}>
                  變更原因 / 稽核備註 (Audit Reason)
                </label>
                <textarea
                  id="user-role-audit-reason"
                  rows={2}
                  placeholder="請輸入權限調整原因以供 Audit Log 追蹤..."
                  value={editReason}
                  onChange={(e) => setEditReason(e.target.value)}
                  style={{ width: "100%", padding: "8px", fontSize: "12px", borderRadius: "4px", border: "1px solid #cbd5e1" }}
                  required
                />
              </div>

              {/* Modal Actions */}
              <div style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}>
                <button
                  type="button"
                  onClick={() => setIsEditModalOpen(false)}
                  style={{
                    padding: "8px 14px",
                    borderRadius: "6px",
                    background: "#f1f5f9",
                    border: "1px solid #cbd5e1",
                    fontSize: "13px",
                    cursor: "pointer",
                  }}
                >
                  取消
                </button>
                <button
                  type="submit"
                  disabled={isSubmitting}
                  style={{
                    padding: "8px 16px",
                    borderRadius: "6px",
                    background: "#2563eb",
                    color: "#ffffff",
                    border: "none",
                    fontSize: "13px",
                    fontWeight: 600,
                    cursor: isSubmitting ? "not-allowed" : "pointer",
                  }}
                  data-testid="save-user-roles-submit"
                >
                  {isSubmitting ? "儲存中..." : "儲存異動並寫入 Audit Trail"}
                </button>
              </div>
            </form>
          </div>
        </div>
      ) : null}

      {/* Invited Credentials Modal */}
      {invitedCredentials ? (
        <div
          style={{
            position: "fixed",
            top: 0,
            left: 0,
            right: 0,
            bottom: 0,
            background: "rgba(15, 23, 42, 0.6)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            padding: "16px",
            boxSizing: "border-box",
            zIndex: 1100,
          }}
          data-testid="invited-credentials-modal"
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="invited-credentials-modal-title"
            style={{
              background: "#ffffff",
              borderRadius: "8px",
              width: "480px",
              maxWidth: "100%",
              boxSizing: "border-box",
              padding: "20px",
              maxHeight: "90vh",
              overflowY: "auto",
              boxShadow: "0 25px 50px -12px rgba(0, 0, 0, 0.25)",
            }}
          >
            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "8px", marginBottom: "12px", color: "#15803d" }}>
              <span style={{ fontSize: "20px" }}>✓</span>
              <h3 id="invited-credentials-modal-title" style={{ margin: 0, fontSize: "16px", color: "#0f172a", minWidth: 0, overflowWrap: "anywhere" }}>邀請已建立（一次性邀請憑證）</h3>
            </div>
            <p style={{ fontSize: "13px", color: "#475569", marginTop: 0, marginBottom: "16px", lineHeight: "1.5", overflowWrap: "anywhere", wordBreak: "break-word" }}>
              登入名稱 <strong>{invitedCredentials.username}</strong> 的帳號尚未建立。請私下交付邀請 ID 與 token；收件者於 /auth/invitations 輸入並設定密碼，首次登入仍需改密碼。憑證僅顯示一次，請勿放入 URL、日誌或公開訊息。
              <br />系統未自動寄送邀請；收件者是否收到尚未確認。複製成功不代表已交付或接受邀請。
              <br />邀請 ID：{invitedCredentials.invitationId}<br />到期時間：{invitedCredentials.expiresAt}
            </p>
            <div
              style={{
                background: "#f1f5f9",
                border: "1px solid #cbd5e1",
                borderRadius: "6px",
                padding: "12px",
                marginBottom: "16px",
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                justifyContent: "space-between",
                gap: "12px",
              }}
            >
              <div style={{ flex: "1 1 240px", minWidth: 0 }}>
                <div style={{ fontSize: "11px", color: "#475569", marginBottom: "2px" }}>一次性邀請 token</div>
                <div
                  style={{
                    fontFamily: "monospace",
                    fontSize: "15px",
                    fontWeight: 700,
                    color: "#0f172a",
                    letterSpacing: "1px",
                    overflowWrap: "anywhere",
                    wordBreak: "break-all",
                  }}
                  data-testid="invited-password-display"
                >
                  {invitedCredentials.token}
                </div>
              </div>
              <button
                type="button"
                disabled={isCopyingPassword}
                onClick={async () => {
                  const attempt = ++copyAttempt.current;
                  setCopiedPassword(false);
                  setCopyPasswordError(null);
                  setIsCopyingPassword(true);
                  try {
                    if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) {
                      throw new Error("Clipboard unavailable");
                    }
                    await navigator.clipboard.writeText([
                      `Invitation ID: ${invitedCredentials.invitationId}`,
                      `Username: ${invitedCredentials.username}`,
                      `Token: ${invitedCredentials.token}`,
                      `Expires: ${invitedCredentials.expiresAt}`,
                    ].join("\n"));
                    if (attempt === copyAttempt.current) setCopiedPassword(true);
                  } catch {
                    if (attempt === copyAttempt.current) {
                      setCopyPasswordError("無法複製邀請，請手動選取上方邀請 ID、登入名稱、token 與到期時間；關閉後無法再次查看。");
                    }
                  } finally {
                    if (attempt === copyAttempt.current) setIsCopyingPassword(false);
                  }
                }}
                style={{
                  flex: "0 0 auto",
                  maxWidth: "100%",
                  whiteSpace: "nowrap",
                  padding: "6px 12px",
                  borderRadius: "4px",
                  background: copiedPassword ? "#15803d" : "#2563eb",
                  color: "#ffffff",
                  border: "none",
                  fontSize: "12px",
                  fontWeight: 600,
                  cursor: "pointer",
                }}
                data-testid="copy-password-button"
              >
                {isCopyingPassword ? "複製中…" : copiedPassword ? "已複製 ✓" : "複製邀請"}
              </button>
            </div>
            {copyPasswordError ? (
              <p role="alert" data-testid="copy-password-error" style={{ margin: "0 0 16px", color: "#b91c1c", fontSize: "13px", overflowWrap: "anywhere" }}>
                {copyPasswordError}
              </p>
            ) : null}
            <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "flex-end", gap: "8px" }}>
              <button
                type="button"
                onClick={() => {
                  copyAttempt.current += 1;
                  setInvitedCredentials(null);
                  setCopiedPassword(false);
                  setIsCopyingPassword(false);
                  setCopyPasswordError(null);
                  // Restore ordinary list loading/error behavior only after
                  // the issuer deliberately dismisses the one-time handoff.
                  void fetchUsers();
                }}
                style={{
                  padding: "8px 16px",
                  borderRadius: "6px",
                  background: "#0f172a",
                  color: "#ffffff",
                  border: "none",
                  fontSize: "13px",
                  fontWeight: 600,
                  cursor: "pointer",
                }}
                data-testid="close-credentials-modal"
              >
                關閉
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {/* Toast message */}
      {toastMessage ? (
        <div
          style={{
            position: "fixed",
            bottom: "24px",
            right: "24px",
            background: "#1e293b",
            color: "#ffffff",
            padding: "10px 16px",
            borderRadius: "6px",
            fontSize: "13px",
            boxShadow: "0 10px 15px -3px rgba(0, 0, 0, 0.3)",
            zIndex: 2000,
          }}
          data-testid="user-role-toast"
        >
          {toastMessage}
        </div>
      ) : null}
    </div>
  );
}

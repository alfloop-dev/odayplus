import type { Metadata } from "next";
import { cookies } from "next/headers";
import { readOperatorReleaseStatus } from "../../lib/auth/operatorReleaseStatus";
import { readDeploymentEnvironment } from "../../../features/operator/operatorEnvironment";
import { webSessionCookieName } from "../../lib/auth/session";
// Keep the client boundary narrow: the barrel also re-exports dormant
// workspaces and would pull them back into the initial route chunks.
import { OperatorAdminConsole } from "../../../features/operator/OperatorAdminConsole";
import { OperatorConsole } from "../../../features/operator/OperatorConsole";
import { OperatorPasswordChange } from "../../../features/operator/OperatorPasswordChange";

export const metadata: Metadata = {
  title: "Operator Console | Oday Plus",
  description: "Oday Plus operator console design prototype",
};

type PageProps = {
  searchParams?: Promise<Record<string, string | string[] | undefined>>;
};

export default async function OperatorPage({ searchParams }: PageProps) {
  const params = (await searchParams) ?? {};

  // Administration and first-login password rotation live on this canonical
  // page (behind the same Web session middleware) rather than new routes:
  // a bootstrap-only platform_admin holds no business read for the console.
  if (params.view === "admin") {
    const cookie = (await cookies()).get(webSessionCookieName)?.value;
    const releaseStatus = await readOperatorReleaseStatus(cookie);
    return <OperatorAdminConsole releaseStatus={releaseStatus} />;
  }
  if (params.view === "password") return <OperatorPasswordChange />;

  // Legacy Market Intelligence deep links converge into the single Network
  // workspace inside OperatorConsole — never mount a second panel outside it.
  const panelValue = Array.isArray(params.panel) ? params.panel[0] : params.panel;
  const wsValue = Array.isArray(params.ws) ? params.ws[0] : params.ws;
  const normalizedParams =
    panelValue === "market-intelligence" && !wsValue
      ? { ...params, ws: "network" }
      : params;

  return (
    <OperatorConsole
      deploymentEnvironment={readDeploymentEnvironment()}
      searchParams={normalizedParams}
    />
  );
}

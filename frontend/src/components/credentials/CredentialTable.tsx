import type { ReactNode } from "react";
import { KeyRound, Link2, Power, RefreshCw, ShieldCheck, X } from "lucide-react";
import { StatusBadge } from "@/components/credentials/StatusBadge";
import { Button } from "@/components/ui/Button";
import { Card } from "@/components/ui/Card";
import { EmptyState } from "@/components/ui/EmptyState";
import { Tooltip } from "@/components/ui/Tooltip";
import { rolesFor } from "@/lib/bindingRoles";
import { isLlmProvider } from "@/lib/llmProviders";
import type { Credential, CredentialKind } from "@/lib/types/credentials";
import { cn, formatDateTime } from "@/lib/utils";
import { providerLabel, sentenceCase } from "@/lib/status";
import { APP_NAME } from "@/lib/branding";

export interface CredentialTableProps {
  credentials: Credential[];
  isAdmin: boolean;
  onRotate(c: Credential): void;
  onVerify(c: Credential): void;
  onToggleDisabled(c: Credential): void;
  onDelete(c: Credential): void;
  onBindings(c: Credential): void;
  verifyingId?: string | null;
}

/** Below sm only the label (with its provider under it), the status and the
 * actions stay, so a phone shows what matters without a sideways scroll. */
const HEADERS: readonly { label: string; phone: boolean }[] = [
  { label: "Label", phone: true },
  { label: "Provider", phone: false },
  { label: "Preview", phone: false },
  { label: "Author", phone: false },
  { label: "Status", phone: true },
  { label: "Bindings", phone: false },
  { label: "Last used", phone: false },
];

/** The credential kind in words, never the stored identifier. */
const KIND_LABELS: Record<CredentialKind, string> = {
  forge_token: "Forge token",
  llm_oauth: "OAuth",
  llm_api_key: "API key",
  ssh_key: "SSH key",
  tailnet_api_key: "Tailnet API key",
  bot_app: "Teams app",
  signing_key: "Signing key",
};

/** An account with no author of its own commits as the deployment's default
 * author. The API does not return that identity, so the cell names it and the
 * tooltip says where it comes from and what it is unless the deployment
 * overrides it (embry0/branding.py). */
const DEFAULT_AUTHOR = `${APP_NAME} default`;
/** Why a Teams app or a signing key has no bindings: there is one of each per deployment, and embry0 reads it by
 * its kind. */
const UNBOUND_TITLE = "Not bound to a role: there is one per deployment, read by its kind";
const DEFAULT_AUTHOR_TITLE =
  "No author set on this account: commits use the deployment's default author, " +
  "EMBRY0_GIT_AUTHOR_NAME <EMBRY0_GIT_AUTHOR_EMAIL>, " +
  "which is embry0 <embry0-bot@users.noreply.github.com> unless the deployment sets them.";

function authorLabel(credential: Credential): string {
  const name = credential.git_author_name;
  const email = credential.git_author_email;
  if (name && email) return `${name} <${email}>`;
  if (name) return name;
  if (email) return `<${email}>`;
  return DEFAULT_AUTHOR;
}

/**
 * Mutating controls are disabled for non-admins. The tooltip sits on a
 * wrapper because a disabled button does not receive pointer events.
 */
function GuardedAction({
  isAdmin,
  label,
  testId,
  onClick,
  disabled = false,
  destructive = false,
  children,
}: {
  isAdmin: boolean;
  label: string;
  testId: string;
  onClick: () => void;
  disabled?: boolean;
  destructive?: boolean;
  children: ReactNode;
}) {
  const button = (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className={cn(
        "h-8 w-8 text-muted-foreground",
        destructive && "hover:bg-destructive/10 hover:text-destructive",
      )}
      data-testid={testId}
      aria-label={label}
      title={isAdmin ? label : undefined}
      disabled={!isAdmin || disabled}
      onClick={onClick}
    >
      {children}
    </Button>
  );
  if (isAdmin) return button;
  return <Tooltip content="Admin scope required">{button}</Tooltip>;
}

export function CredentialTable({
  credentials,
  isAdmin,
  onRotate,
  onVerify,
  onToggleDisabled,
  onDelete,
  onBindings,
  verifyingId,
}: CredentialTableProps) {
  if (credentials.length === 0) {
    return (
      <Card className="p-0">
        <EmptyState
          icon={KeyRound}
          title="No credentials yet"
          description="Run embry0 credentials import-env to import forge tokens from the orchestrator environment."
        />
      </Card>
    );
  }

  return (
    <Card className="p-0">
      <div className="overflow-x-auto">
        <table className="data-table">
          <thead>
            <tr className="text-[11px] font-medium">
              {HEADERS.map(({ label, phone }) => (
                <th key={label} scope="col" className={phone ? undefined : "hidden sm:table-cell"}>
                  {label}
                </th>
              ))}
              <th scope="col" className="text-right">
                Actions
              </th>
            </tr>
          </thead>
          <tbody>
            {credentials.map((credential) => {
              const verifying = verifyingId === credential.id;
              const author = authorLabel(credential);
              const bindable = rolesFor(credential.kind).length > 0;
              return (
                <tr
                  key={credential.id}
                  data-testid="credential-row"
                >
                  <td>
                    <div className="font-mono text-xs text-foreground">{credential.label}</div>
                    <div className="text-xs text-muted-foreground sm:hidden">{providerLabel(credential.provider)}</div>
                    {credential.verified_login && (
                      <div className="text-xs text-muted-foreground">{credential.verified_login}</div>
                    )}
                  </td>
                  <td className="hidden sm:table-cell">
                    <div>{providerLabel(credential.provider)}</div>
                    <div className="text-xs text-muted-foreground">
                      {isLlmProvider(credential.provider)
                        ? KIND_LABELS[credential.kind] ?? sentenceCase(credential.kind)
                        : credential.host}
                    </div>
                  </td>
                  <td className="hidden font-mono text-xs text-muted-foreground sm:table-cell">
                    {credential.masked_preview}
                  </td>
                  <td
                    className={cn(
                      "hidden px-4 py-3 text-xs sm:table-cell",
                      author === DEFAULT_AUTHOR && "text-muted-foreground",
                    )}
                    title={author === DEFAULT_AUTHOR ? DEFAULT_AUTHOR_TITLE : undefined}
                  >
                    {author}
                  </td>
                  <td>
                    <StatusBadge credential={credential} />
                  </td>
                  <td className="hidden sm:table-cell">
                    {bindable ? (
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        className="h-8 px-2 font-mono text-xs"
                        aria-label={`Show ${credential.binding_count} bindings`}
                        onClick={() => onBindings(credential)}
                      >
                        {credential.binding_count}
                      </Button>
                    ) : (
                      <span className="px-2 text-xs text-muted-foreground" title={UNBOUND_TITLE}>
                        none
                      </span>
                    )}
                  </td>
                  <td className="hidden whitespace-nowrap text-xs text-muted-foreground sm:table-cell">
                    {credential.last_used_at ? formatDateTime(credential.last_used_at) : "never"}
                  </td>
                  <td className="text-right">
                    {/* Three to a line below sm, one line above. */}
                    <div className="ml-auto flex max-w-[6.5rem] flex-wrap items-center justify-end gap-1 sm:max-w-none sm:flex-nowrap">
                      <GuardedAction
                        isAdmin={isAdmin}
                        label="Rotate credential"
                        testId="credential-rotate"
                        onClick={() => onRotate(credential)}
                      >
                        <RefreshCw className="h-3.5 w-3.5" />
                      </GuardedAction>
                      <GuardedAction
                        isAdmin={isAdmin}
                        label={verifying ? "Verifying credential" : "Verify credential"}
                        testId="credential-verify"
                        disabled={verifying}
                        onClick={() => onVerify(credential)}
                      >
                        <ShieldCheck className="h-3.5 w-3.5" />
                      </GuardedAction>
                      <GuardedAction
                        isAdmin={isAdmin}
                        label={credential.status === "disabled" ? "Enable credential" : "Disable credential"}
                        testId="credential-toggle"
                        onClick={() => onToggleDisabled(credential)}
                      >
                        <Power className="h-3.5 w-3.5" />
                      </GuardedAction>
                      <GuardedAction
                        isAdmin={isAdmin}
                        label="Delete credential"
                        testId="credential-delete"
                        destructive
                        onClick={() => onDelete(credential)}
                      >
                        <X className="h-3.5 w-3.5" />
                      </GuardedAction>
                      {bindable && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-sm"
                          className="h-8 w-8 text-muted-foreground"
                          data-testid="credential-bindings"
                          aria-label="Show bindings"
                          title="Bindings"
                          onClick={() => onBindings(credential)}
                        >
                          <Link2 className="h-3.5 w-3.5" />
                        </Button>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

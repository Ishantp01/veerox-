"use client";

import { useEffect } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  CreditCard,
  LayoutDashboard,
  FileText,
  Paperclip,
  Brain,
  Bot,
  MessagesSquare,
  Phone,
  UserCheck,
  AlertTriangle,
  CalendarCheck,
  CalendarClock,
  BarChart3,
  TrendingUp,
  Megaphone,
  Repeat,
  Settings,
  LogIn,
  LogOut,
  X,
  Building2,
  UsersRound,
  LifeBuoy,
  Gauge,
  Cloud,
  type LucideIcon,
} from "lucide-react";
import { useAuth } from "@/lib/auth-context";
import { ONBORDA_NAV_IDS } from "@/lib/onboarding/tours";
import { featureForRoute, isFeatureDisabled } from "@/lib/orgFeatures";
import { WhatsappIcon } from "@/components/ui/whatsapp-icon";

interface NavItem {
  href: string;
  label: string;
  /** Most items use a lucide icon; WhatsApp-channel items use the real
   * WhatsappIcon glyph instead (same size/className/strokeWidth surface). */
  Icon: LucideIcon | typeof WhatsappIcon;
  /** Fixed icon tint (independent of active state) — mirrors the mockup's
   * per-channel colored icons (WhatsApp green, AI purple, …) for the
   * Communication group. Omitted elsewhere so those icons keep the
   * default/active-driven color. */
  iconClassName?: string;
}

interface NavGroup {
  label: string;
  items: NavItem[];
}

// One persistent sidebar grouped by function (not by channel) — replaces the
// old WhatsApp/Calling tab switcher. AI Calling / AI WhatsApp each link to
// their channel root; the conversations/leads/human-support/settings pages that
// used to be flat top-level items now live as secondary nav within each
// channel section (see components/layout/section-tabs.tsx).
// Base groups every user sees. The "Platform" group (Organizations
// directory) is appended only for superuser sessions — see Nav() below —
// since it lists every org on the platform, not just the caller's own.
const GROUPS: NavGroup[] = [
  {
    label: "Main",
    items: [{ href: "/", label: "Dashboard", Icon: LayoutDashboard }],
  },
  {
    label: "Communication",
    items: [
      { href: "/chat", label: "Chat", Icon: MessagesSquare, iconClassName: "text-primary-500" },
      { href: "/calling", label: "AI Calling", Icon: Phone, iconClassName: "text-purple-500" },
      { href: "/calling/agents", label: "Voice Agents (EL)", Icon: Bot, iconClassName: "text-purple-400" },
      { href: "/whatsapp", label: "AI WhatsApp", Icon: WhatsappIcon, iconClassName: "text-green-500" },
      { href: "/whatsapp/templates", label: "WhatsApp Templates", Icon: FileText, iconClassName: "text-blue-400" },
      { href: "/whatsapp/media", label: "WhatsApp Media", Icon: WhatsappIcon, iconClassName: "text-green-500" },
      { href: "/conversation-engine", label: "Conversation Engine", Icon: Brain, iconClassName: "text-purple-500" },
    ],
  },
  {
    label: "CRM",
    items: [
      { href: "/crm/leads", label: "Leads", Icon: UserCheck },
      { href: "/crm/appointments", label: "Appointments", Icon: CalendarClock },
      { href: "/follow-up-tasks", label: "Follow-up Tasks", Icon: CalendarCheck },
      { href: "/human-support", label: "Human Support", Icon: AlertTriangle },
    ],
  },
  {
    label: "Analytics",
    items: [
      { href: "/reports", label: "Reports", Icon: BarChart3 },
      { href: "/analytics/sales", label: "Sales Dashboard", Icon: TrendingUp },
      { href: "/usage", label: "Usage & Billing", Icon: Gauge },
    ],
  },
  {
    label: "Campaigns",
    items: [
      { href: "/automation/campaigns/voice", label: "Voice Campaigns", Icon: Megaphone, iconClassName: "text-purple-500" },
      { href: "/automation/campaigns/whatsapp", label: "WhatsApp Campaigns", Icon: Megaphone, iconClassName: "text-green-500" },
    ],
  },
  {
    label: "Automated Follow-up",
    items: [
      { href: "/automation/follow-ups/voice", label: "Voice Follow-ups", Icon: Repeat, iconClassName: "text-purple-500" },
      { href: "/automation/follow-ups/whatsapp", label: "WhatsApp Follow-ups", Icon: Repeat, iconClassName: "text-green-500" },
    ],
  },
  {
    label: "Settings",
    items: [
      { href: "/plans", label: "Plans & Payments", Icon: CreditCard },
      { href: "/team", label: "Team", Icon: UsersRound },
      { href: "/settings", label: "Settings", Icon: Settings },
      { href: "/support", label: "Support", Icon: LifeBuoy },
    ],
  },
];

// Platform-wide items, shown in their own "Platform" group — visibility per
// item differs (see Nav() below): Organizations exposes every org's
// billing/tokens and stays superuser-only, while Support Tickets is scoped
// to org membership (any Veerox staff account, not just the superuser) via
// `user.is_platform_org`.
const ORGANIZATIONS_ITEM: NavItem = { href: "/organizations", label: "Organizations", Icon: Building2 };
const ORG_USAGE_ITEM: NavItem = { href: "/organizations/usage", label: "AWS Reconciliation", Icon: Cloud };
const SUPPORT_TICKETS_ITEM: NavItem = { href: "/support-tickets", label: "Support Tickets", Icon: LifeBuoy };

const ALL_HREFS = [
  ...GROUPS,
  { label: "Platform", items: [ORGANIZATIONS_ITEM, ORG_USAGE_ITEM, SUPPORT_TICKETS_ITEM] },
].flatMap((group) => group.items.map((item) => item.href));

// Exact match on a group root ("/", "/calling", "/whatsapp", ...) — otherwise
// every sub-route would also match its section's own root by prefix. A root
// is anything another nav item's href is nested under (e.g. "/whatsapp" vs.
// "/whatsapp/templates"). Prefix match everywhere else so e.g.
// "/crm/leads/123" keeps "Leads" highlighted.
function isActive(pathname: string, href: string): boolean {
  const isRoot = href === "/" || ALL_HREFS.some((other) => other !== href && other.startsWith(`${href}/`));
  if (isRoot) return pathname === href;
  return pathname === href || pathname.startsWith(`${href}/`);
}

export interface NavProps {
  /** Mobile/tablet drawer open state (ignored at the `lg` breakpoint and up,
   * where the sidebar is always visible statically). */
  mobileOpen?: boolean;
  /** Called to dismiss the mobile drawer (backdrop click, Escape, nav link tap). */
  onCloseMobile?: () => void;
}

// Org-level pages (team management, connection settings) — visible to the
// org's admin, hidden for a plain "member" so they land on their working
// tools only, not the org's back office.
const MEMBER_RESTRICTED_HREFS = new Set(["/plans", "/team", "/settings", "/conversation-engine"]);

export default function Nav({ mobileOpen = false, onCloseMobile }: NavProps) {
  const pathname = usePathname();
  const { isAuthenticated, logout, user } = useAuth();
  const isRestrictedMember = user?.role === "member" && !user?.is_superuser;
  const isPlatformTeam = user?.is_superuser || user?.is_platform_org;
  const platformItems: NavItem[] = [];
  if (user?.is_superuser) platformItems.push(ORGANIZATIONS_ITEM, ORG_USAGE_ITEM);
  if (isPlatformTeam) platformItems.push(SUPPORT_TICKETS_ITEM);
  const platformGroup: NavGroup | null =
    platformItems.length > 0 ? { label: "Platform", items: platformItems } : null;
  const groups = (platformGroup ? [...GROUPS, platformGroup] : GROUPS)
    .map((group) => ({
      ...group,
      items: group.items.filter((item) => {
        if (isRestrictedMember && MEMBER_RESTRICTED_HREFS.has(item.href)) return false;
        // Mutually exclusive with Support Tickets: the Veerox team triages
        // the queue there and doesn't need to raise tickets to itself.
        if (item.href === "/support" && isPlatformTeam) return false;
        // Platform admin has restricted this org from the feature backing
        // this page (apps/api/deps.py's require_feature) — hide it rather
        // than let it 403. Platform-org sessions are exempt server-side and
        // always carry enabled_features === null.
        const feature = featureForRoute(item.href);
        if (feature && isFeatureDisabled(user?.enabled_features ?? null, feature)) return false;
        return true;
      }),
    }))
    .filter((group) => group.items.length > 0);

  // Close the mobile drawer whenever the route changes instead of requiring
  // a second tap.
  useEffect(() => {
    onCloseMobile?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pathname]);

  return (
    <>
      {/* Backdrop — mobile/tablet only, sits below the drawer and above page content. */}
      {mobileOpen && (
        <div
          aria-hidden
          onClick={onCloseMobile}
          className="fixed inset-0 z-40 bg-slate-900/60 backdrop-blur-sm lg:hidden"
        />
      )}
      <nav
        className={`fixed inset-y-0 left-0 z-50 flex h-screen w-72 max-w-[85vw] flex-col overflow-y-auto border-r border-slate-200 bg-white px-3 py-6 shrink-0 transition-transform duration-200 ease-out lg:sticky lg:top-0 lg:z-0 lg:w-64 lg:max-w-none lg:translate-x-0 dark:border-slate-700 dark:bg-slate-900 ${
          mobileOpen ? "translate-x-0 shadow-2xl" : "-translate-x-full"
        }`}
      >
        {/* Logo — same slot/size as the old <img>, just a looping video.
            Cropped to a rounded square (object-cover zooms into the center)
            so it reads as a compact logo mark instead of a wide letterboxed
            clip with its dark background showing as a bar. */}
        <div className="mb-6 px-3 flex items-center justify-between gap-2.5">
          <div className="w-full max-w-[240px] overflow-hidden rounded-xl dark:bg-white dark:px-2 dark:py-1">
            <img
              src="/logo-wordmark.png"
              alt="Work Assign Ai"
              className="h-auto w-full object-contain"
            />
          </div>
          <button
            type="button"
            onClick={onCloseMobile}
            aria-label="Close navigation"
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 lg:hidden dark:text-slate-500 dark:hover:bg-slate-800 dark:hover:text-slate-200"
          >
            <X size={18} aria-hidden />
          </button>
        </div>

        {/* Grouped nav — not flex-1: on tall viewports with a short list
            (e.g. a plain member with several items hidden, or a superuser
            with just a couple of platform items) forcing this to fill all
            remaining height left a large dead gap above the footer. Login
            /footer now follow directly in normal flow instead of
            being pinned to the very bottom. */}
        <div className="flex flex-col gap-5">
          {groups.map((group) => (
            <div key={group.label}>
              <p className="px-3 mb-1.5 text-[10px] font-bold uppercase tracking-widest text-slate-400 dark:text-slate-600">
                {group.label}
              </p>
              <ul className="flex flex-col gap-0.5">
                {group.items.map(({ href, label, Icon, iconClassName }) => {
                  const active = isActive(pathname, href);
                  return (
                    <li key={href}>
                      <Link
                        href={href}
                        id={ONBORDA_NAV_IDS[href]}
                        className={`relative flex items-center gap-3 rounded-lg border-l-[3px] px-3 py-2 text-sm font-medium transition-all duration-150 ${
                          active
                            ? "border-primary-500 bg-primary-50 text-slate-900 dark:border-primary-500 dark:bg-primary-600/10 dark:text-primary-400"
                            : "border-transparent text-slate-500 hover:bg-slate-100 hover:text-slate-800 dark:text-slate-500 dark:hover:bg-slate-800 dark:hover:text-slate-200"
                        }`}
                      >
                        <Icon
                          size={16}
                          strokeWidth={2}
                          className={`shrink-0 ${iconClassName ?? (active ? "text-primary-600 dark:text-primary-400" : "")}`}
                        />
                        {label}
                      </Link>
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </div>

        {/* Login/Logout + Footer — follows the nav list directly instead of
            being pinned to the bottom, so a short list doesn't leave a big
            dead gap above it (see the comment on the nav-list div above). */}
        <div className="mt-6">
          {isAuthenticated ? (
            <button
              type="button"
              onClick={logout}
              className="flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium text-slate-500 transition-colors duration-150 hover:bg-slate-100 hover:text-slate-800 dark:hover:bg-slate-800 dark:hover:text-slate-200"
            >
              <LogOut size={16} className="shrink-0" />
              Logout
            </button>
          ) : (
            <Link
              href="/login"
              className={`flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition-colors duration-150 ${
                pathname === "/login"
                  ? "bg-primary-50 text-slate-900 dark:bg-slate-800 dark:text-white"
                  : "text-slate-500 hover:bg-slate-100 hover:text-slate-800 dark:hover:bg-slate-800 dark:hover:text-slate-200"
              }`}
            >
              <LogIn size={16} className="shrink-0" />
              Login
            </Link>
          )}

          <div className="px-3 py-3 mt-2 border-t border-slate-200 flex items-center gap-2.5 dark:border-slate-700">
            <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-white ring-1 ring-slate-200 dark:ring-white/10">
              <img src="/icon-mark.png" alt="Work Assign Ai" className="h-5 w-5 object-contain" />
            </div>
            <div>
              <p className="text-xs font-medium text-slate-500 dark:text-slate-400">v0.1.0</p>
              <p className="text-[11px] text-slate-400 dark:text-slate-600">Voice + WhatsApp Agent</p>
            </div>
          </div>
        </div>
      </nav>
    </>
  );
}

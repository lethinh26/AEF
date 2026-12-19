"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useRef, useState, type ReactNode } from "react";
import { ApiStatus } from "./api-status";
import { Icon } from "./icon";

const groups = [
  {
    label: "CONTROL ROOM",
    items: [{ label: "Overview", href: "/", icon: "grid" as const }],
  },
  {
    label: "INTELLIGENCE",
    items: [
      { label: "Goals", href: "/goals", icon: "target" as const },
      { label: "World Model", href: "/world", icon: "box" as const },
      { label: "Sources", href: "/sources", icon: "network" as const },
      { label: "Opportunities", href: "/opportunities", icon: "sparkles" as const },
    ],
  },
  {
    label: "EXECUTION",
    items: [
      { label: "Portfolio", href: "/portfolio", icon: "activity" as const },
      { label: "Missions", href: "/missions", icon: "rocket" as const },
      { label: "Approvals", href: "/approvals", icon: "shield" as const },
      { label: "Governance", href: "/governance", icon: "controls" as const },
      { label: "Providers", href: "/providers", icon: "settings" as const },
      { label: "Evidence", href: "/evidence", icon: "file" as const },
    ],
  },
];

function Sidebar({ activeHref }: { activeHref?: string }) {
  const [expanded, setExpanded] = useState(false);
  const toggle = useRef<HTMLButtonElement>(null);

  return (
    <aside className="sidebar" onKeyDown={event => {
      if (expanded && event.key === "Escape") {
        setExpanded(false);
        toggle.current?.focus();
      }
    }}>
      <Link className="brand" href="/" onClick={() => setExpanded(false)} aria-label="AEO home">
        <span className="brand-mark" aria-hidden="true"><span>A</span><i /></span>
        <span className="brand-copy"><strong>AEO</strong><small>ENGINEERING OS</small></span>
      </Link>

      <button ref={toggle} type="button" className="menu-toggle secondary-action" aria-controls="workspace-nav" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? "Close" : "Menu"}
        <svg aria-hidden="true" width="18" height="18" viewBox="0 0 18 18" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
          <path d={expanded ? "M4 4l10 10M4 14L14 4" : "M2 4h14M2 9h14M2 14h14"} />
        </svg>
      </button>
      <nav id="workspace-nav" aria-label="Main navigation" className="navigation">
        {groups.map((group) => (
          <div className="nav-group" key={group.label}>
            <div className="nav-group-label">{group.label}</div>
            <div className="nav-items">
              {group.items.map(item => (
                <Link className="nav-item" aria-current={item.href === activeHref ? "page" : undefined} href={item.href} key={item.href} onClick={() => setExpanded(false)}>
                  <Icon name={item.icon} size={19} /> {item.label}
                </Link>
              ))}
            </div>
          </div>
        ))}
      </nav>

      <div className="sidebar-footer"><Icon name="shield" /> <span>Mission execution requires scope, policy, budget and independent verification.</span></div>
    </aside>
  );
}

export function WorkspaceShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const current = groups.map(group => group.items).flat().find(item =>
    pathname === item.href || pathname.startsWith(item.href + "/")
  );

  return (
    <div className="app-frame">
      <Sidebar key={pathname} activeHref={current?.href} />

      <div className="shell-main">
        <header className="topbar">
          <div className="breadcrumb"><span>Workspace</span><b>/</b> {current?.label ?? "Control room"}</div>
          <div className="topbar-actions"><ApiStatus /><Link aria-label="Provider settings" className="icon-button" href="/providers"><Icon name="settings" size={16} /></Link></div>
        </header>
        <div className="shell-content">{children}</div>
      </div>
    </div>
  );
}

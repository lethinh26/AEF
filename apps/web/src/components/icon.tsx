type IconName = "grid" | "target" | "network" | "sparkles" | "rocket" | "shield" | "activity" | "settings" | "box" | "arrow" | "file" | "controls";

export function Icon({ name, size = 17 }: { name: IconName; size?: number }) {
  const shared = {
    "aria-hidden": true as const,
    fill: "none",
    height: size,
    stroke: "currentColor",
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    strokeWidth: 1.7,
    viewBox: "0 0 24 24",
    width: size,
  };

  switch (name) {
    case "arrow":
      return <svg {...shared}><path d="M4 12h16m-6-6 6 6-6 6" /></svg>;
    case "file":
      return <svg {...shared}><path d="M5 3h9l5 5v13H5zM14 3v5h5M9 12h6M9 16h4" /></svg>;
    case "controls":
      return <svg {...shared}><path d="M3 7h5m4 0h9M3 17h10m4 0h4" /><circle cx="10" cy="7" r="2" /><circle cx="15" cy="17" r="2" /></svg>;
    case "grid":
      return <svg {...shared}><rect x="3.5" y="3.5" width="6.5" height="6.5" rx="1.5" /><rect x="14" y="3.5" width="6.5" height="6.5" rx="1.5" /><rect x="3.5" y="14" width="6.5" height="6.5" rx="1.5" /><rect x="14" y="14" width="6.5" height="6.5" rx="1.5" /></svg>;
    case "target":
      return <svg {...shared}><circle cx="12" cy="12" r="8.5" /><circle cx="12" cy="12" r="4.5" /><circle cx="12" cy="12" r="1" /></svg>;
    case "network":
      return <svg {...shared}><circle cx="5" cy="7" r="2" /><circle cx="19" cy="6" r="2" /><circle cx="12" cy="18" r="2" /><path d="m7 8.2 3.4 7.4M17.2 7.7l-3.7 8M7.2 7.1l9.6-.6" /></svg>;
    case "sparkles":
      return <svg {...shared}><path d="m12 3 1.5 5.5L19 10l-5.5 1.5L12 17l-1.5-5.5L5 10l5.5-1.5L12 3Z" /><path d="m19 16 .7 2.3L22 19l-2.3.7L19 22l-.7-2.3L16 19l2.3-.7L19 16Z" /></svg>;
    case "rocket":
      return <svg {...shared}><path d="M14.5 4.5c2.2-1.4 4.3-1.7 5-1 .7.7.4 2.8-1 5l-5.2 7.8-5.6-5.6 6.8-6.2Z" /><path d="m7.7 10.3-3.2.8-2 3.2 5.1.1M13.7 16.3l-.8 3.2-3.2 2-.1-5.1" /><circle cx="15.7" cy="8.3" r="1.4" /></svg>;
    case "shield":
      return <svg {...shared}><path d="M12 3 20 6v5.3c0 4.6-3.1 7.9-8 9.7-4.9-1.8-8-5.1-8-9.7V6l8-3Z" /><path d="m8.5 12 2.2 2.2 4.8-4.8" /></svg>;
    case "activity":
      return <svg {...shared}><path d="M3 12h4l2.1-6 4.1 12 2.2-6H21" /></svg>;
    case "settings":
      return <svg {...shared}><path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6 7 7M17 17l1.4 1.4M18.4 5.6 17 7M7 17l-1.4 1.4" /><circle cx="12" cy="12" r="3.5" /></svg>;
    case "box":
      return <svg {...shared}><path d="m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Z" /><path d="m4.5 7.8 7.5 4.3 7.5-4.3M12 12.1V21M8 5.2l8 4.5" /></svg>;
  }
}

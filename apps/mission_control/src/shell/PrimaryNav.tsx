import { useLayoutEffect, useRef, type ReactNode } from "react";

export type NavItem = {
  id: string;
  label: string;
  icon: ReactNode;
  count?: number;
  onClick: () => void;
};

/**
 * The floating primary navigation pill. Its look (raised group, recessed sliding
 * indicator) is reserved for primary navigation; page-level tabs use their own style.
 */
export function PrimaryNav({ items, active }: { items: NavItem[]; active: string | null }) {
  const nav = useRef<HTMLElement>(null);
  const measured = useRef(false);

  useLayoutEffect(() => {
    const root = nav.current;
    if (!root) return;
    const place = () => {
      const current = active ? root.querySelector<HTMLElement>(`[data-nav="${active}"]`) : null;
      if (!current) {
        root.dataset.idle = "true";
        return;
      }
      root.style.setProperty("--ind-x", `${current.offsetLeft}px`);
      root.style.setProperty("--ind-w", `${current.offsetWidth}px`);
      delete root.dataset.idle;
      if (!measured.current) {
        // First placement is instant; later changes spring.
        measured.current = true;
        requestAnimationFrame(() => requestAnimationFrame(() => (root.dataset.ready = "true")));
      }
    };
    place();
    const observer = new ResizeObserver(place);
    observer.observe(root);
    void document.fonts?.ready.then(place);
    return () => observer.disconnect();
  }, [active, items.length]);

  return (
    <nav ref={nav} aria-label="Workspace" className="topbar-nav" data-idle={active ? undefined : "true"}>
      <span className="nav-indicator" aria-hidden="true" />
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          className="nav-item"
          data-nav={item.id}
          aria-current={active === item.id ? "page" : undefined}
          onClick={item.onClick}
        >
          {item.icon}
          <span>{item.label}</span>
          {item.count ? <span className="nav-count">{item.count}</span> : null}
        </button>
      ))}
    </nav>
  );
}

/** Opens Settings → Model connections in place (App re-reads the route on popstate). */
export const MODEL_SETTINGS_HREF = "?view=settings&section=models";

export function ConnectModelLink() {
  return (
    <a
      href={MODEL_SETTINGS_HREF}
      data-testid="connect-model-link"
      onClick={(e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
        e.preventDefault();
        window.history.pushState(null, "", MODEL_SETTINGS_HREF);
        window.dispatchEvent(new PopStateEvent("popstate"));
      }}
    >
      Connect a model in Settings → Model connections
    </a>
  );
}

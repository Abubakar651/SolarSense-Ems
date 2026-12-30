export default function AppRouteLoading() {
  return (
    <section className="route-loading" aria-busy="true" aria-label="Loading page">
      <div className="page-h">
        <div className="skel skel-title" />
      </div>
      <div className="kpi-strip">
        <div className="skel skel-kpi" />
        <div className="skel skel-kpi" />
        <div className="skel skel-kpi" />
        <div className="skel skel-kpi" />
      </div>
      <div className="skel skel-plate" />
    </section>
  );
}

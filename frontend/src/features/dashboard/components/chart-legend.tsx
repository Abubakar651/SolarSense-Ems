/** Legend under the dashboard chart title (decorative: the chart has its own text alternative). */
export function ChartLegend({ hasActuals = false }: { hasActuals?: boolean }) {
  return (
    <div className="legend" aria-hidden="true">
      <span title="Solar generation (kW)">
        <i className="sw sw-solar" />
        Solar
      </span>
      <span title="Solar consumed directly by your home">
        <i className="sw sw-solar-used" />
        Solar used
      </span>
      <span title="Household electricity demand (kW)">
        <i className="sw line" />
        Home load
      </span>
      <span title="Battery state of charge (%)">
        <i className="sw" />
        Battery %
      </span>
      <span title="Peak tariff hours">
        <i className="sw hatch" />
        Peak
      </span>
      {hasActuals && (
        <span title="Dashed lines show forecast/plan hours">
          <i className="sw sw-dashed" />
          Plan
        </span>
      )}
    </div>
  );
}

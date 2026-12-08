export function cityActivity(activity) {
  return activity?.source === "syracuse_public";
}

export function activitySource(activity) {
  if (!cityActivity(activity)) return "Based on monitored plates";
  const { latest_issue_date, sync_failed } = activity.dataset;
  const latest = new Intl.DateTimeFormat("en-US", {
    dateStyle: "medium",
    timeZone: "UTC",
  }).format(new Date(`${latest_issue_date}T12:00:00Z`));
  return `Syracuse open data · Tickets through ${latest}${sync_failed ? " · Latest sync failed" : ""}`;
}

export function activityEvidence(street, city) {
  if (city) {
    return street.score == null
      ? "A frequency estimate needs a mapped street with tickets in the selected period and at least four comparable dates."
      : `${new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 1 }).format(street.score)} of comparable dates (${street.distinct_days} of ${street.observed_days}) had at least one recorded ticket at this hour.`;
  }
  return street.score == null
    ? "Fewer than three tickets at this hour across two dates."
    : "Color shows the share of ticketed dates with a ticket at this hour.";
}

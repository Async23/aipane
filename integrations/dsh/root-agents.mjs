// Older DSH registries track live ownership directly. Current DSH marks
// delegated sessions with origin "subagent". Ordinary forks can have a parent.
export function rootAgents(registry) {
  if (typeof registry.roots === "function") return registry.roots()
  return registry.list().filter(agent => {
    const header = agent.session?.header
    return header != null && header.origin !== "subagent"
  })
}

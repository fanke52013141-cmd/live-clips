export function allVisibleClipsSelected(selected: ReadonlySet<string>, visibleIds: readonly string[]): boolean {
  return visibleIds.length > 0 && visibleIds.every(id => selected.has(id))
}

/** Toggle just the current search results; selections hidden by the filter are unchanged. */
export function toggleVisibleClips(selectedIds: readonly string[], visibleIds: readonly string[]): string[] {
  const selected = new Set(selectedIds)
  if (allVisibleClipsSelected(selected, visibleIds)) {
    for (const id of visibleIds) selected.delete(id)
  } else {
    for (const id of visibleIds) selected.add(id)
  }
  return [...selected]
}

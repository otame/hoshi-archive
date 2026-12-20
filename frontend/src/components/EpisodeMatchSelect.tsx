/** 逐集调整时，同一份字幕或发布只能手动指定给一集。 */
export function EpisodeMatchSelect({
  episode, label, fallback, choices, items, disabled, change,
}: {
  episode: string;
  label: string;
  fallback: string;
  choices: Record<string, string>;
  items: { id: string; label: string; disabled?: boolean }[];
  disabled?: boolean;
  change: (id: string) => void;
}) {
  const used = new Map(Object.entries(choices).filter(([key]) => key !== episode)
    .map(([key, id]) => [id, key]));
  return (
    <select autoFocus aria-label={episode + " 的" + label} disabled={disabled}
      value={choices[episode] || ""} onChange={e => change(e.target.value)}>
      <option value="">{fallback}</option>
      {items.map(item => (
        <option key={item.id} value={item.id} disabled={item.disabled || used.has(item.id)}>
          {item.label}{used.has(item.id) && " · 已指定给 " + used.get(item.id)}
        </option>
      ))}
    </select>
  );
}

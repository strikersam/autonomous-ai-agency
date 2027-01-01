/** A task title for people: without the prefixes the agency uses to file its own work. */
export function taskTitle(title) {
  const text = String(title || '').trim();
  const scan = text.match(/^company:([\w.-]+):([\w-]+)$/);
  const plain = scan
    ? `${scan[2].replace(/[-_]+/g, ' ')} (${scan[1]})`
    : text.replace(/^\[portfolio\]\s*/i, '').replace(/^agency:\s*/i, '');
  return plain ? plain[0].toUpperCase() + plain.slice(1) : 'Untitled task';
}

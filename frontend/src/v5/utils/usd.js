/** "$1.25", and four decimals under a cent so a real cost never reads as "$0.00". */
export function usd(n) {
  const v = Number(n) || 0;
  return `$${v.toFixed(v > 0 && v < 0.01 ? 4 : 2)}`;
}

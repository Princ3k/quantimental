/**
 * The daily snapshot of every stock the scan measures.
 *
 * One static file carrying all 503 S&P constituents, published by the same
 * GitHub Action that produces the unusual feed. It exists so that anything
 * needing *a particular* stock's numbers — a per-stock page, a home-screen
 * widget — can have them without an API call.
 *
 * That matters more than it sounds. A page for AAPL needs AAPL's numbers
 * whether or not AAPL had an interesting day, and 503 pages fetching them from
 * our own API would put an unauthenticated request behind every page view and
 * every crawl. Instead: 19 KB gzipped, served from a CDN, cached by Next.
 *
 * Keys are short because this carries 503 rows; the published file documents
 * them in its own `fields` block.
 */

export const SNAPSHOT_URL =
  process.env.NEXT_PUBLIC_SNAPSHOT_URL ??
  'https://raw.githubusercontent.com/Princ3k/quantimental/main/public/snapshot.json'

/**
 * How long a fetched snapshot stays warm in Next's data cache.
 *
 * The page's own `export const revalidate` must be a literal — Next statically
 * analyses it — so the stock page repeats 1800 rather than importing this.
 * Keep the two in step.
 */
export const SNAPSHOT_REVALIDATE_SECONDS = 1800

export interface SnapshotStock {
  /** Ticker. */
  t: string
  /** Company name. */
  n: string
  /** GICS sector. */
  s: string
  /** Price. */
  p: number
  /** Change percent today. */
  c: number
  /** Multiple of this stock's typical daily move. */
  x: number
  /** Typical daily move, as a percentage. */
  d: number
  /** Change percent over two weeks. */
  w: number
  /** One-sentence description, written by the backend so wording never forks. */
  h: string
  /** Two-week direction. */
  st: 'rising' | 'falling' | 'steady'
  /**
   * How this move compares to its sector and the market — the difference
   * between "your stock fell" and "everything fell".
   */
  ctx?: string
  /** The market's move today, as the median of the scanned universe. */
  mkt?: number
  /** This sector's move today, as the median of its members. */
  sec?: number
  /** News articles per day. Absent when coverage could not be measured. */
  v?: number
  /**
   * Multiple of this stock's own normal coverage. Absent until the attention
   * archive holds enough history to say — which is the honest answer for its
   * first weeks, and better than a number computed from four observations.
   */
  vx?: number
  /**
   * The newest headline about this company at the last sweep.
   *
   * Here because `vx` cannot see the stories that matter most. Velocity
   * saturates at 240 articles a day, and the most-covered names sit on that
   * ceiling every session — NVDA's baseline *is* 240, so its largest possible
   * multiple is 1.00x. On the day its CEO resigned it published `vx 0.7`.
   *
   * Quoted, never summarised, and never presented as the reason for a move.
   * It is what was being written, shown beside what the price did, with the
   * reader left to judge — the same separation `f` keeps.
   */
  nw?: {
    /** The headline, verbatim. Trimmed with an ellipsis past 180 characters. */
    h: string
    /** The publisher. */
    src?: string | null
    /** When it was published (UTC, ISO 8601). */
    at?: string | null
  }
  /**
   * What this company's coverage was about, written from the archived
   * headlines and 8-K text.
   *
   * Only on rows the scan already flagged — a move worth twice the stock's
   * typical day, or coverage at three times its own baseline. Everything else
   * gets `nw` and nothing more, because there is nothing to characterise.
   *
   * It describes the coverage and never its effect on the price. The generator
   * is held to that by two tests it has to pass before publishing: one for
   * forecasting, one for causal language. A sentence that fails either is
   * replaced by a template built from the same evidence, which is what `src`
   * distinguishes.
   */
  y?: {
    /** The sentence. At most 240 characters. */
    s: string
    /** `llm` when a model wrote it, `template` when the deterministic path did. */
    src: 'llm' | 'template'
  }
  /**
   * The 8-K this company filed for this session, if it filed one.
   *
   * Present on roughly twenty rows a day. It is a fact about a document, not
   * an explanation of the move — the two happened on the same day, and the
   * reader is shown both and left to judge. Anything that renders this must
   * keep that separation.
   */
  f?: {
    /** SEC Form 8-K item codes, most notable first. */
    i: string[]
    /** What the filing reported, in plain English. */
    p: string
    /** When EDGAR accepted it (UTC, ISO 8601). */
    a: string
    /** The filing on EDGAR. Item 8.01 says nothing on its own; this does. */
    u?: string | null
  }
}

export interface Snapshot {
  as_of: string | null
  generated_at: string
  count: number
  stocks: SnapshotStock[]
}

/**
 * Fetch the snapshot, or null when it is unavailable.
 *
 * Cached by Next for `SNAPSHOT_REVALIDATE_SECONDS`, so 503 pages rendering in
 * the same window share a single fetch rather than making one each.
 */
export async function getSnapshot(): Promise<Snapshot | null> {
  try {
    const response = await fetch(SNAPSHOT_URL, {
      next: { revalidate: SNAPSHOT_REVALIDATE_SECONDS },
    })
    if (!response.ok) return null

    const payload: unknown = await response.json()
    if (
      !payload ||
      typeof payload !== 'object' ||
      !Array.isArray((payload as Snapshot).stocks)
    ) {
      return null
    }
    return payload as Snapshot
  } catch {
    return null
  }
}

/** One stock from the snapshot, matched case-insensitively. */
export async function getSnapshotStock(ticker: string): Promise<SnapshotStock | null> {
  const snapshot = await getSnapshot()
  if (!snapshot) return null

  const wanted = ticker.toUpperCase()
  return snapshot.stocks.find((s) => s.t.toUpperCase() === wanted) ?? null
}

/**
 * The canonical origin, used for absolute URLs in metadata and the sitemap.
 *
 * The default is the real domain rather than the Vercel one on purpose. This
 * value ends up in `metadataBase`, every canonical tag, every OG url and all
 * 518 sitemap entries — so an unset env var in any build context would quietly
 * publish a second, competing copy of the whole site at the vercel.app origin.
 * That is the kind of mistake nothing reports and search engines do notice.
 */
export const SITE_URL =
  process.env.NEXT_PUBLIC_SITE_URL ?? 'https://www.thequantimental.com'

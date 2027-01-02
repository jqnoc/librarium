# Changelog

All notable changes to Librarium will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Add chapter tracking with inclusive page-range totals, optional skipped entries, CRUD controls, inferred per-reading completion dates with the first date emphasized in book and series tables, left-aligned reading counts, automatic consecutive numbering across preceding numbered-series volumes, aggregate chapter tables on Series details with a persisted per-series volume-number visibility toggle, and a conditional annual chapter-completions chart with a cover-table drill-down that preserves each reread
- Add an all-years Calendar mode with descending year rows, optional monthly organization or one books row per year, four persisted cover-size options including Extra Large, larger untruncated cover previews sorted by first reading date, 1rem cover-cell padding, 6px cover spacing, selectable current/five/all-year scopes, custom year ranges, continuous month selection with aggregated activity details, persistent calendar selector state, and the organization checkbox positioned after the scope and range controls
- add Event sources with address, map coordinates, natural-language date ranges, and purchase-source selection
- Add incremental SHA-256 image snapshots that deduplicate unchanged full-size images, restore each database with its matching image manifest, and finalize snapshots without relying on a Windows-incompatible directory rename
- Add a reusable session-based back button with bounded history across page visits, including POST redirects and refreshes, while clearing stale single-entry history before dashboard fallback redirects and treating Series sort variants as one page
- Add optional dates to annotations with persisted date/page sorting across books
- Add unchecked-by-default per-book `Group by Day` and `Summarize by Day` options for organizing reading-session rows under left-aligned day separators or standard-styled daily aggregate rows, hiding the redundant Date heading text and cells in grouped mode while retaining the header background, hiding only the Actions heading text in summary mode, emphasizing pages and duration in every view, collapsing the redundant Date cell when both are enabled, while preserving individual session actions and keeping only the Actions column flexible
- Add a hover-visible download icon to full character portraits for exporting the original image
- Add a persisted deceased status for characters with a skull marker after the name on character cards
- Add a Start Session action beside the active Reading card and show Resume Last Session there with a distinct continuation icon when the last session is from today, reusing its saved page range, date, and elapsed time and removing the redundant session-row action
- Add Markdown downloads for each book's classification and character data without portraits
- Add a read-only `Wind and Truth` classification analysis comparing the target taxonomy with existing classified books and recommending normalization and cross-book review
- Add a read-only JqnOC taxonomy duplicate audit covering all 723 books, effective work-level classifications, semantic duplicate candidates, affected books, and false-positive guidance
- Add timed Reading-card sessions for page-based readings with book identity, centered live page ranges using page deltas, Space-bar pause/resume control, pause-to-edit spinboxes that preserve manual adjustments when saved, selected-reading attachment, X-only closing, a content-sized responsive dialog with a concise four-action horizontal annotation toolbar and a full-width lower action row preserving the rendered Save Session minimum, Ctrl + Enter bullet insertion, Ctrl + ç `#### ` heading insertion, and `### ` heading initialization for new annotations, centered playback controls beneath the annotation row, paused Classification/Add Quote/Add Word/Add Annotation dialogs that close only through their X buttons or successful saves, a rich-text toolbar for session quotes, book-scoped persistence for Dictionary Source, Dictionary Language, and Translation Language selections, public dictionary lookup, translation, latest-annotation editing, and New Annotation flow
- Add persisted per-book Daily or Weekly finish plans using one expected finish date, with inclusive daily or calendar-week page and time targets based on the selected reading's progress and reading pace, including current-period progress, actual time read, and goal-reached states
- Add selected-reading infographic exports with the cover, header reading dates, a colored timeline marking actual reading days, a centered star rating pill in the Overall Rating card, rating, progress, pace, time, and reading-day statistics
- Add maximized startup with a native maximize/restore control and draggable blue title bar
- Add Book Details Classification with a confirmation flow to clear every category, plus configurable Similar Works ranked across selected taxonomy categories and grouped by linked work using pooled value-level Dice scoring so broader overlaps are not outranked by sparse exact matches
- Add an Index taxonomy audit with single-column category clouds that show each value's book count in parentheses, CSV export, alphabetized values, and Library Health links
- Add a persistent dark-mode toggle for the global header
- Add a UTF-8 Markdown download for each book's annotations, sorted by page while preserving Markdown headings inside each annotation and rendering horizontal-rule separators correctly
- Add book character annotations with Name, Description, Biography, multiple optional portraits rendered at 825:1120 with per-portrait captions and a starred card portrait, required Importance, multi-select Role fields, inline unlabeled translated colored badges, responsive summary card grids with protected name rows, full-width bubble rows, and description rows, right-aligned portrait thumbnails with flowing description text, detail galleries with captions below portraits and previous/next navigation, portrait management during Book Details and Reading Session create/edit flows, consistent annotation form styling, manual drag-and-drop ordering, position preservation after inline edits, and restoration of character data and full-resolution portraits when undoing book deletion
- Add taxonomy guidance for character Importance, expanded multi-select Roles including Investigator, Victim, Suspect, and Confidant, one-line Descriptions, and whole-book Biographies sized to the character's significance
- Add an Ending Satisfaction rating dimension under Story & Plot to record how satisfying, fitting, earned, and effective a book's conclusion is

### Changed
- Let Activity charts and the Dashboard Reading Heatmap switch between Pages and Time and persist each selection across sessions; add a persisted week-count spinbox defaulting to 104 weeks and allow the Dashboard heatmap to cover all recorded history with a theme-matched nonlinear gradient scaled to the visible range, plus multiline daily-total and per-book tooltips
- Make all interactive date pickers start weeks on Monday using the existing Flatpickr calendar
- Make AppData the sole storage location for databases, full-size images, and backups, and remove Dropbox authentication and synchronization
- Fit character detail dialogs to the narrowest no-scroll width without scrollbar-induced measurement errors, refit after font or content reflow, retain 1rem viewport margins and responsive stacking, size caption bubbles to text, and reveal portrait controls on hover or keyboard focus
- Remove the redundant close icon from Character detail modals while retaining backdrop and Escape dismissal
- Match Character edit dialog controls to the shared form styling and tighten its field spacing
- Organize Book Details into persistent accessible peer tabs ordered Readings, Rating, Classification, Similar Works, Characters, Annotations, Quotes, Words, and Editions while keeping the hero and summary visible
- Store classification once per linked work, migrate existing edition values into the canonical work record, and keep linked editions synchronized when edited or unlinked
- Reorganize the shared Add New Book and Edit Metadata forms with consistent field ordering, full-width row-based classification editing on the Book Details tab, modal character editing, a wider single-column classification editor dialog with shared-book counts and whitish bubble backgrounds, and aligned publication, contributor, source, and binding fields
- consolidate taxonomy guidance into the canonical guide, define major genres, separate Forms from Subgenres, clarify category boundaries, designate High Fantasy over Epic Fantasy and Secondary World Fantasy, document controlled values including Epic as a canonical Form, add Cozy Mystery and Mystery Fiction as Fiction Subgenres, add v2.1 whole-work Subgenre and Theme/Subject principles plus a classification workflow, and require classification requests to follow the guide in Copilot instructions
- Separate Genres from Tags with independent Book Details, Dashboard, and Global Stats displays
- Refine Currently Reading cards with clearer progress and time hierarchy, estimated time remaining, shorter duration labels, and reread progress scoped to the current reading
- Allow Words of the Day to be edited directly from the Dashboard and saved to their books
- Expand the Dashboard Top Rated shelf to 25 books while preserving its existing height
- Improve Author cards with grammatical reading metrics, sorting by books read or time read, and a real-time name filter that hides non-matching cards
- Make Reading Session annotation controls use five equal-width columns, keep session controls in three equal-width columns, and stabilize the responsive dialog width for long book titles
- Calculate session-table progress to one decimal place from cumulative audiobook listening time or paper-book pages, omit manual progress entry for audiobooks, and show per-session pace as `pages/hour` with signed average differences and centered comparison bars in a separate titleless column between Pace and Actions, coloring bars from slowest red through fastest green along a constant-lightness OKLCH hue arc based on the visible session or day range
- Match the spacing between annotation section headings and their first cards
- Swap the Quotes and Annotations sections on the Book Details page

### Fixed
- Size yearly infographic stat badges to the requested image dimensions and available header width, and render semicolon-separated authors as a localized human-readable list
- Gift acquisitions now appear as received gifts from their donor in Dashboard Recent Activity and Calendar instead of as bought purchases
- Books with Wishlist and Draft statuses are now excluded from the Books by Status Over Time chart
- Restore the compact global header layout after moving the Reading Session character selector into its dialog
- Show every reading when `Show All Readings` is enabled on the Library page
- Include time-only audiobook sessions in daily and period activity summaries, display listening durations in the Dashboard, Calendar, and yearly activity feeds, and count audiobook-only days as reading activity

## [2.1.0] — 2026-07-11

### Added
- Book word annotations now support synonyms, allowing users to enter synonyms when adding or editing a word, displaying them between the definition and translation on both the book detail page and the dashboard's Word of the Day spotlight
- Wishlist book status for books you want to buy, including form/filter support, badge and chart styling, and a dashboard cover shelf so planned purchases stay visible
- Global stats now include clickable Time Read and Authors Read yearly charts with new `/stats/year/<year>/time` and `/stats/year/<year>/authors` detail pages that reuse the Library card-view layout; both pages show value-only badges (time in `h m s`, reading days, book/author count) without label prefixes, and the Authors Read page adds persisted sort/order controls
- Edit Author Details page now shows sections in the order: Life Details, Biography, Photo, Identity
- "Generate Infographic" button at the bottom of the Books Finished in YYYY page exports a PNG image with a dark-themed layout showing all book covers in an auto-fitted grid, the year, stat badges (book count, pages read, reading days, hours read), per-book rating pill styled like the Library card-view badge with a `#e3bc37` star fill, yellow border, and blue score text, the Librarium version in the footer, and an accent separator; the modal can now infer height from width when the user specifies books per row, persists that books-per-row preference, honors that explicit row width before downloading, and now uses the active app language for exported labels
- Sources now support place-specific metadata for physical stores and library sources, including address, permanent-closure status, and map coordinates; the Sources tab keeps a single-table layout sorted by name, now shows source names with their locations in parentheses, greys out permanently closed source names instead of showing a badge, reduces the details column to address-or-URL-only content with the map-focus icon next to the address, hides the notes column, plots coordinate-backed places on an interactive map with source-type-colored markers whose closed places use muted greyed variants, keeps the map beneath the sticky top menu, and appends source locations inside source dropdown labels before the source type when a location is available

### Changed
- Use a three-stop Reading Sessions pace gradient with the original red minimum, `#FFBC42` total-average anchor, and green maximum, interpolated in linear-light RGB
- Database queries and thumbnail endpoints (`book_cover_thumb` and `author_photo_thumb`) optimized to retrieve both the hash and thumbnail BLOB in a single database hit, preventing redundant SQL executions and speeding up page load times on thumbnail grids
- Period-to-day conversion helper `_build_yearly_book_activity` and `_collect_activity_events` optimized to resolve spans and compute page/second distributions concurrently in a single date-parsing pass
- Sources now use a single `name` field across the schema, management page, and book acquisition forms; the legacy `short_name` column is migrated away and existing rows fall back to it only if `name` was empty
- Authors tab cards now use the same cover-card layout as the Authors Read in YYYY page, with a single "N books" badge and no pen-name line; author card images use a 4:5 portrait aspect ratio
- Versioning paradigm updated: `APP_VERSION` and `package.json` are now bumped to `x.y.z-beta` as soon as the Unreleased changelog section contains any entry (minor bump for `Added`/`Changed`, patch bump for `Fixed`/`Removed` only); the beta suffix is stripped when a release is cut
- Dashboard rows now render in the order: Recent Activity / Last Books Acquired / Top Rated, Author Spotlight / Records, Format & Source / Languages, then full-width Wishlist, full-width To Be Read, then standalone Series Progress, Library Health, and Tag Cloud sections
- Dashboard's Last Books Acquired shelf now merges owned, gifted, and borrowed books and shows the acquisition date plus lender/source details for borrowed entries
- Dashboard's TBR pile now includes a persisted sort selector that can show a random set, the most recently acquired books, or the least recently acquired books; entries without an acquisition date sort as the oldest books, sort changes now update the shelf in place without reloading or resetting the page scroll, and both the Wishlist and TBR cover rows now show as many books as fit their current width without clipping
- Library selector in the header now uses staged multi-selection like SciY Product Management, with an explicit All Libraries shortcut plus Cancel and Apply actions that persist the chosen subset; the dropdown also renders the current All Libraries state as fully checked instead of appearing empty

### Fixed
- Borrowed-book acquisitions now appear in the Dashboard Recent Activity feed and Calendar events, and calendar year navigation now includes years that only have borrowed-book dates

## [2.0.0] — 2026-04-19

### Added
- Mandatory Dropbox integration: app now requires Dropbox authentication at startup; all user databases, `users.json`, and backups are synced to the `Apps/LibrariumApp` folder in the user's Dropbox account
- OAuth2 PKCE flow for Dropbox authentication with refresh token persistence; auth tokens stored in local `auth.json`; the browser callback now stays a close-tab confirmation page instead of turning into a second Librarium surface
- New routes: `/auth/login`, `/auth/start`, `/auth/callback`, `/auth/logout`, `/auth/status` for the Dropbox OAuth flow
- Periodic background sync (every 5 minutes) uploads modified databases to Dropbox using content-hash change detection
- Startup sync: on launch, the app downloads the latest databases and `users.json` from Dropbox before presenting the user selection screen
- Dropbox sync indicator (small Dropbox icon) in the navigation bar when connected
- Dropbox account info bar on the users page showing display name, email, and a disconnect button
- Auth login, waiting, success, and startup-sync templates for the Dropbox OAuth and initial sync flows
- Full i18n support (EN / ES) for all Dropbox auth and sync strings
- CSS styles for auth pages, Dropbox account bar, and sync badge
- Author pen-name support: books can keep showing the pen name while author links resolve to a canonical author page, and canonical author pages now aggregate books published under linked pen names
- Product opportunity review document in `OPPORTUNITIES.md` capturing future feature and improvement ideas for later prioritisation

### Changed
- Portable Windows builds now bundle the Flask backend as a standalone executable via PyInstaller, so the packaged app no longer depends on a system Python installation
- Development startup and backend packaging now prefer the repository `.venv` interpreter when available before falling back to the system `python`
- Internal Copilot instructions now require staging newly created repository files with `git add` so intentional additions are not missed from commits
- Book word annotations now support an optional translated term plus a translation-language selector, remember the last selected translation language in the word editor, and show translations on the book detail page and dashboard word spotlights
- Annotation editor now uses Markdown instead of raw HTML; a dedicated Markdown toolbar provides formatting buttons for bold, italic, strikethrough, headings, lists, blockquotes, links, code, and horizontal rules
- Books Bought page: card view now shows a 📅 calendar emoji before the purchase date; person sources always show 👤 regardless of gift status; gifts display "🎁 Gift" in the price slot (with price appended if available) instead of only showing the price with a gift emoji
- Books Bought page now shows source-type-aware emojis (🏪 physical store, 🌐 web store, 🏛️ library, 🎁 gift, 👤 person) instead of a generic "Location:" label, removes the redundant "Date:" prefix, and shows 🎁 instead of 💰 on the price when the book was a gift
- Calendar view no longer limits visible book covers to 4 per cell; all covers are shown using the existing flex-wrap layout
- Series list page now loads significantly faster by fetching all series covers in a single batched SQL query instead of one query per series
- Backups are now uploaded to a `/backups/` folder in Dropbox alongside user databases; remote backups are pruned to keep 5 per user
- `check_user_selected` middleware now validates the current user cookie against `users.json`, auto-recovers stale cookies, checks Dropbox authentication before user selection, and exempts `/api/shutdown-backup` so quitting still works before login completes
- Electron shutdown now uses a single validated `/api/shutdown-backup` path, and quitting can be cancelled when backup or Dropbox sync fails instead of silently proceeding
- Shutdown sync now uploads each user's database to Dropbox once, then creates backup copies via server-side Dropbox copy (`files_copy_v2`) instead of re-uploading the full database as a backup; startup backups no longer trigger a redundant Dropbox upload
- Dropbox sync at startup now runs in a background thread so Flask starts immediately and Electron can connect; a "Syncing with Dropbox…" loading page is shown until the download and migrations finish
- Dropbox file downloads now skip re-downloading when the local file's content hash already matches the remote, avoiding unnecessary 249 MB transfers on subsequent launches
- Image externalization: book covers and author photos are now stored as individual files on disk (`DATA_DIR/images/<user>/covers/` and `authors/`) instead of SQLite BLOBs, reducing database size from ~244 MB to ~57 MB; thumbnails remain in the DB; images are synced individually to Dropbox; a one-time migration extracts existing BLOBs to files and VACUUMs the database
- Dashboard, library, activity, and yearly stats routes now share normalized daily-activity helpers, bulk rating/edition lookups, and new SQLite indexes so period-aware summaries render with fewer repeated queries

### Fixed
- Quote of the Day on the Dashboard and book-detail quotes now render curly quotes correctly instead of showing literal `\u201c` / `\u201d` escape sequences; also fixes HTML formatting within quotes being escaped
- Library filter, sort, and tag controls now correctly stay on the `/library` page instead of redirecting to the Dashboard
- Tag Cloud links in the Stats page now navigate to the Library filtered by that tag instead of the Dashboard
- New Book and Edit Metadata pages now support the legacy `window.librariumI18n.apply()` call path again, and missing translation keys for `nav.minimize`, `book.colTime`, and the 404 dashboard CTA are now defined consistently
- Dashboard totals, activity views, yearly stats, cumulative charts, and book-detail progress charts now distribute reading periods across their actual date spans, infer period time consistently instead of lumping all period activity onto the end date, and compile cleanly after the yearly stats template update

## [1.2.0] — 2026-04-12

### Added
- Annotations system: quotes, annotations, and words per book edition with dedicated database tables, full CRUD (add, edit, delete) inline on the book detail page; quotes and annotations ordered by page number (null-page entries last), words ordered alphabetically in a responsive grid
- Bookly PDF import on the edit metadata page: upload a Bookly summary PDF to automatically extract and import quotes, annotations, and words; optional checkbox to clear existing annotations before importing; quotation marks are automatically stripped from extracted quotes
- "Quote of the Day" and "Words of the Day" spotlight sections on the dashboard, placed between Currently Reading and This Year at a Glance; quote is random from any book, words are random per language
- Quotes section on the author detail page showing all quotes from the author's books in a randomised three-column masonry layout
- Rich-text editing toolbar (bold, italic, underline, strikethrough, headings, lists, links) for quote, annotation, and word textareas on the book detail page
- Language-aware quotation marks: quotes from Spanish and Galician books display with «» guillemets, all others use “” curly double quotes; applied on the book detail page, dashboard spotlight, and author detail page
- Full i18n support (EN / ES) for all annotation and spotlight strings
- Dashboard page (`/`) as the new landing page with hero stats ribbon, currently reading books, this-year-at-a-glance with YoY comparison (books, pages, and time), streaks & consistency, reading heatmap (52 weeks), comprehensive recent activity feed (50 items with thumbnails and agglutinated events per book per day: date shown first, then action description with book name as link; read pages are summed, started/finished/bought/borrowed/gifted events are merged into a single line with proper comma/and conjunction; bought entries show store name and price; borrowed entries show source name; time display omits the "0h" prefix when under one hour), "Last Books Owned" section (50 most recent owned books with human-readable messages: bought/gift with date, source, and price; scrollable, side-by-side with Recent Activity), top-rated books, records, format & source donut charts, tag cloud, author spotlight (4 random authors), series progress, language diversity, dynamic TBR pile (15 random books), and expanded library health nudges (unrated, no cover, no photo, no tags, abandoned, no pages, no summary, no author)
- Dashboard link in the navigation bar; logo now links to the dashboard
- Full i18n support (EN / ES) for all new dashboard strings
- Calendar page (`/calendar`) with navigable month view: year and month dropdown selectors (month list adapts based on the current year), previous/next arrows and "Today" shortcut, book cover thumbnails in each day cell (up to 4 per day with +N overflow), click-to-expand detail panel, multi-date selection (Ctrl-click to toggle individual dates, Shift-click for ranges) with per-book agglutinated stats when multiple dates are selected, and today highlight
- Agglutinated year activity summary per book as a new section on the yearly stats page (`/stats/year/<year>`), with cover thumbnails, book links, and proper comma/and conjunction (between the Per-book Cumulative Pages chart and Reading Sessions table)
- "Books Bought by Year" bar chart on the global statistics page (`/stats`), placed between the Time Read chart and the Status Timeline; clicking a bar navigates to a new detail page (`/stats/year/<year>/bought`) listing all books bought that year with cover, author, purchase date, location, price, and gift indicator; card/list view toggle (saved in localStorage); sortable by date, title, author, or price
- Full i18n support (EN / ES) for all calendar strings including day-of-week headers and month names

### Fixed
- Year Activity Summary on yearly stats page now renders HTML correctly (fixed Jinja2 auto-escaping of `<span>` tags in agglutinated output)
- Calendar detail panel date display now respects the app's i18n language setting instead of always using the browser locale

### Changed
- Annotations, Quotes, and Words sections on the book detail page moved from after Reading Periods to between Reading Stats and Reading Sessions
- Dashboard "Words of the Day" renamed from "Word of the Day" to reflect multi-language display
- Dashboard "Books Bought this Year" section replaced with "Last Books Owned" showing the 50 most recent owned books with human-readable messages (bought on date at place with price in italics; received as a gift from person on date)
- Dashboard "Recent Activity" feed restyled: date shown first, then action text with book title as a clickable link (e.g. "Read 6 pages of *Book Title* (33m)"); borrowed items show source name
- Dashboard TBR pile reduced from 30 to 15 random books
- Library page moved from `/` to `/library`; all existing library links and redirects updated accordingly
- Removed stats ribbon from the library index page (moved to dashboard)
- Removed summary record cards (highest rated, longest, shortest, most re-read) from the global stats page (moved to dashboard)
- Removed streaks & consistency, heatmap, estimated finish dates, and personal records from the activity page (moved to dashboard)
- 404 page now links back to the dashboard instead of the library

## [1.1.0] — 2026-04-05

### Added
- Custom 404 error page with themed styling and i18n support (EN / ES)
- GitHub Release badge in `README.md` linking to the latest release
- Social preview image (`static/social-preview.png`) for the GitHub repository, using the project logo and theme gradient
- Tag Cloud on the global statistics page now renders tags as clickable pill-shaped hyperlinks that filter the library index by tag; most frequent tags are highlighted with the accent colour
- "Building & Releasing" section in `README.md` with step-by-step instructions for building the portable executable, tagging, and creating a GitHub Release

### Changed
- User databases and `users.json` are now stored in the platform's application data directory (`%APPDATA%/Librarium` on Windows, `~/Library/Application Support/Librarium` on macOS, `~/.local/share/Librarium` on Linux) instead of a `data/` folder next to the application; existing data is automatically migrated on first run
- Library multi-select dropdown: clicking a library name now switches to that single library; only clicking the checkbox enables multi-selection
- Library dropdown checkboxes restyled with custom appearance using the Librarium accent colour (`--lb-gold`) instead of the browser default blue
- `--lb-accent` CSS variable now explicitly defined (`#EC8F8D`) so all accent-coloured controls use the brand colour consistently
- Copilot agent directives rewritten to match actual codebase: corrected rating dimensions (39 â†’ 51, 7 â†’ 9 groups), migrations (15 â†’ 22), template filters (4 â†’ 5), routes (40 â†’ 51), database schema, helper functions, CSS theme description, multi-library mechanism, file conventions, and line-count references
- `README.md` Data Storage section updated to reflect AppData paths; release badge now links to the actual releases page; project structure tree no longer shows a misleading `data/` folder

## [1.0.0] — 2026-04-05

First stable release.

### Added
- `LICENSE.md` — Creative Commons Attribution-NonCommercial-NoDerivatives 4.0 International license

### Changed
- Complete `README.md` rewrite reflecting the actual state of the project: Electron shell, multi-user system, per-user databases, ISBN lookup, 51-dimension rating system (9 groups), tags (replacing genres), multi-library checkbox selector, shared authors/sources, updated project structure, technologies table, and license section

## [0.14.1] — 2026-04-05

### Fixed
- Fixed a bug with the new multiple library view

## [0.14.0] — 2026-04-05

### Added
- Multi-library checkbox selector: the library dropdown is now a multi-select checkbox dropdown, allowing any combination of libraries to be active at once.
- Library selector field on the new-book form, so new books can be assigned to any library regardless of the current view filter.
- Two new rating groups for visual media (manga, comics, graphic novels, BD): **Visual Art** (6 dimensions) and **Sequential Narrative** (6 dimensions), bringing the total to 51 dimensions across 9 groups.

### Changed
- `_get_current_library_id()` replaced by `_get_selected_library_ids()` returning a list of selected library IDs.
- `_lib_filter()` now accepts a list of IDs and generates `IN (?, "¦)` clauses when multiple libraries are selected.
- Library selection cookie format changed from single ID to comma-separated list (backward-compatible with old single-ID cookies).

### Removed
- "All" pseudo-library option (replaced by multi-checkbox selection where all checkboxes checked is equivalent).

## [0.13.0] — 2026-04-05

### Added
- "All" option in the library selector: when selected, all pages and statistics aggregate data across every library in the database.
- Library selector combobox on the edit-metadata page, allowing a book to be moved from one library to another.
- `_lib_filter()` helper function for dynamic per-query library filtering (returns pass-through `1=1` in All mode).

### Fixed
- Tag Cloud section on the global statistics page is now positioned at the end of the page, after Top Authors.
- Reading Heat Map weekday labels (Mon, Wed, Fri) now align correctly with their corresponding data rows.

### Changed
- `_get_current_library_id()` returns `0` for the All-libraries pseudo-selection.
- All library-filtered SQL queries (~46) converted from static `library_id = ?` to dynamic `_lib_filter()` pattern.

## [0.12.0] — 2026-04-03

### Added
- Database path is now always `data/` inside the project folder, both in Electron and development mode (`_get_app_data_dir()` removed).
- Database path is displayed as a non-editable label in the Manage Libraries dialog.
- Tags section on book detail page: tags are shown as clickable bubbles after the Ratings section, sorted alphabetically. Clicking a tag filters the library index to books sharing that tag.
- Tag filter banner on the library index page with a clear button.

### Changed
- "Anonymous" authors are no longer rendered as hyperlinks in book detail metadata and are excluded from the Authors listing page.
- Copilot instructions updated to reflect `data/` as the canonical database location.

## [0.11.0] — 2026-04-02

### Added
- Genreâ†’Tags merge: all existing genre values are migrated into the tags field (deduplicated, case-insensitive). The genre field is no longer used in the UI — only tags remain.
- ISBN lookup now populates the tags field instead of genre.
- New edition prefill copies tags from the primary edition.

### Fixed
- Status timeline chart ("Books by Status Over Time") now correctly aggregates readings from all editions of a work, not just the primary edition. This fixes undercounting for books read as secondary editions.
- Status timeline same-date transition sort bug: when a reading starts and finishes on the same date, the "reading" event now correctly precedes the "finished" event instead of being sorted alphabetically.
- Snap-to-actual-status correction at the present date ensures the timeline matches the current database status for edge cases.

### Changed
- Removed genre input from new-book and edit-metadata forms (replaced by tags field).
- Removed genre display from book detail page (replaced by tags).
- Removed "Books by Genre" bar chart and "Genre Cloud" from global statistics page; only the "Tag Cloud" remains.
- Removed genre-related i18n keys (`book.genre`, `bookForm.genre`, `stats.byGenre`, `stats.genreCloud`).

## [0.10.0] — 2026-04-02

### Added
- Shared authors across libraries: authors are now global entities no longer scoped to a single library. Duplicate author records are merged automatically, keeping the richest data (longest bio, photo, dates).
- Shared sources across libraries: sources are now global, with duplicate records merged by name during migration.
- Author gender field (`male`, `female`, `unknown`) with dropdown in the edit-author form and display on the author detail page.
- Tags per book (semicolon-separated free text) with datalist autocomplete on the new-book and edit-metadata forms.
- Tag word cloud on the global statistics page, rendered alongside a genre cloud using CSS-based proportional sizing.
- Status timeline chart now has time-range radio buttons: All Time, Last 5 Years, and Last Year, with localStorage persistence.

### Changed
- Genre counting in global statistics now correctly splits multi-genre fields by semicolons instead of treating the whole field as one value.

### Fixed
- Genre values are normalised to title case via a database migration, preventing duplicate entries caused by inconsistent capitalisation.
- Changelog entries for versions 0.8.0 through 0.9.1 reformatted to match the established capitalised, multi-line style of earlier entries.

## [0.9.1] — 2026-04-01

### Fixed
- Add `init_schema()` function that creates all base tables (`books`, `sessions`, `periods`, `readings`, `ratings`, `sources`, `libraries`, `series`, `authors`, `book_series`) and the default "Books" library for brand-new user databases; new users no longer get an empty database with no tables.
- Remove `if not DB_PATH.exists(): return` guard from `_run_all_migrations()` and call `init_schema()` first so creating a fresh user database correctly initialises all tables before running (now-idempotent) migrations.
- Replace unreliable native `<datalist>` click behaviour with a custom autocomplete dropdown (`autocomplete.js`) that opens on a single click, filters as you type, and re-opens after typing "; " for multi-value fields (Author, Genre, Language, Publisher, etc.).
- Remove duplicated and non-functional datalist JS from `edit_metadata.html` and `new_book.html` script blocks.

## [0.9.0] — 2026-04-01

### Added
- Backup directory picker in the library management modal with input field and save button.
- i18n keys for backup directory UI (`backup.directory`, `backup.dirDefault`, `backup.saveDir`, `backup.dirHint`) in EN and ES.
- Datalist dropdowns open on single click (Author, Genre, Language, Publisher, etc.).
- Datalist dropdowns reopen automatically after typing "; " for multi-value entry.

### Changed
- Simplify navbar user badge to show only the name without the avatar circle.
- Expose `backup_dir` in template context via `inject_library_context()`.

## [0.8.1] — 2026-04-01

### Fixed
- Define missing `_run_all_migrations()` function that was called but never implemented, crashing user creation and switching.
- Create `users.html` template for the user selection / creation screen that was missing despite backend routes being in place.
- Make startup migration block user-aware: iterate over all registered users' databases instead of assuming a single `librarium.db`.

### Added
- Current user name displayed in the navbar header.
- CSS styles for the user selection page and navbar user badge.
- i18n keys for user management UI (EN and ES).

## [0.8.0] — 2026-03-28

### Added
- Focus `librarySearch` when pressing Ctrl/Cmd+F on the Library page (focuses and selects existing text; prevents default browser find).

## [0.7.1] — 2026-03-28

### Changed
- update `.github/copilot-instructions.md` to require a version bump and changelog update for every code-modifying request

## [0.7.0] — 2026-03-28

### Added
- "Add Book" modal dialog with two options: "Add Manually" and "Add From ISBN"; replaces the old direct link in navbar and empty states.
- ISBN lookup via Open Library API (`/api/isbn_lookup`): fetches title, author, publisher, pages, genre, cover image, and pre-populates the new book form.
- Cover image auto-download from ISBN lookup URL when no file is uploaded manually.
- Author photo thumbnail system: `photo_thumb` column on authors, `migrate_add_photo_thumb()` migration with backfill, and `/author_photo_thumb/<name>` route with ETag caching.
- `_format_duration_hms()` helper for displaying time in hours, minutes, and seconds without day rounding.
- Tooltip on the "Total Time Read" stat tile showing the full H:M:S breakdown.
- i18n keys: `addBook.title`, `addBook.manually`, `addBook.fromIsbn`, `addBook.isbnPlaceholder`, `addBook.search`, `bookForm.coverFromIsbn`.

### Changed
- Consolidated all colour palettes into a single "Librarium" theme (formerly Hone); removed Orange, Mori, Kawara, Umi, Hinode, and Sora palette definitions from CSS and all palette-switching code from `base.html`.
- Authors list page now uses thumbnail photos (`author_photo_thumb`) and thumbnail book covers (`book_cover_thumb`) with `loading="lazy"`.
- Series list page now uses `book_cover_thumb` for collage images with `loading="lazy"`.
- Electron `BrowserWindow` uses `backgroundThrottling: false` to prevent the window going blank on Alt+Tab focus return.
- Taskbar icon upgraded from low-resolution `favicon.ico` (879 B) to high-resolution `logo.png` (192 KB) for crisp display.
- Library list-view column checkboxes now render with their saved state immediately (inline script before paint), eliminating the flash of all-checked â†’ restored state.

### Fixed
- Column toggle checkboxes (Publication Date, Publisher, Rating, Pages, Language) no longer flash as checked then unchecked on Library page load.
- Book detail, author detail, and series detail pages now use full-size cover images instead of thumbnails (thumbnails are kept only for list pages).
- Library search now splits the query into individual words and requires all words to be present, so "Stephen King" correctly matches books whose author is stored as "King, Stephen".
- ISBN field in the Add Book form now preserves the original value with dashes (e.g. `978-3-16-148410-0`) as typed or returned by the lookup, rather than stripping formatting characters.

## [0.6.0] — 2026-03-28

### Added
- Loading splash screen with logo and spinner shown while the Flask backend starts up; closes automatically when the main window is ready.
- Shutdown overlay with spinner displayed when the close button is clicked, while the database backup runs before quitting.
- Dynamic search filter on the library index — filters card, cover, and list views by title, subtitle, or author in real time.
- Image thumbnail system: a 300 px-wide JPEG thumbnail is generated on cover upload and stored in the new `cover_thumb` column; library listing views, author detail, series detail, edition cards, and yearly stats now serve the lightweight thumbnail instead of the full-size cover.
- `/cover_thumb/<book_id>` route to serve thumbnails with ETag caching.
- `migrate_add_cover_thumb()` migration (idempotent) that adds the column and backfills thumbnails for existing covers.
- Edition cards in the book detail page now display cover images in a side-by-side layout with larger card dimensions.
- i18n keys: `index.searchPlaceholder`, `backup.shuttingDown`.

### Fixed
- "Most Books Read at Once" tooltip on the activity page no longer clipped by the parent card's `overflow: hidden` (uses `:has()` to allow overflow on the records-grid container).

## [0.5.0] — 2026-03-27

### Added
- Electron shell wrapping the Flask backend — the app now opens in its own window instead of requiring a browser.
- Dynamic port allocation via `findFreePort()`, eliminating port conflicts.
- External links open in the default browser instead of inside the app.
- `main.js` (Electron main process), `preload.js` (sandboxed renderer bridge), and `package.json` with Electron dependency and build config.
- `APP_VERSION` constant in `app.py`, exposed to all templates and displayed in the footer.
- `CHANGELOG.md` (this file).
- "Books Owned" stat tile on the library index page.
- "Time Read by Year" bar chart on the global statistics page.
- Frameless fullscreen Electron window (no OS title bar or menu bar).
- In-app close button (âœ•) next to the EN|ES toggle; creates a database backup before quitting.
- `Librarium.vbs` launcher — opens Electron without a visible console window.
- Latin epigraph on the Library page header.
- Hover tooltip on the "Most Books Read at Once" activity card showing the list of books.

### Fixed
- `progress_pct` now included in session and period queries on book detail.
- `sqlite3.Row` `.get()` `AttributeError` in `edit_session` and `edit_reading_period` replaced with bracket notation.
- GUI settings (view mode, column selection, etc.) now persist across Electron restarts by using a deterministic preferred port.

### Changed
- `app.py` startup block reads `LIBRARIUM_PORT` and `LIBRARIUM_ELECTRON` environment variables; debug mode disabled under Electron.
- `run-librarium.bat` delegates to `Librarium.vbs` for silent launch.

## [0.4.0] — 2026-03-26

### Added
- "Show All Editions" and "Show All Readings" checkboxes on the library index with cookie persistence.
- "Show All Editions" checkbox on the author detail page.
- `_build_index_per_reading()` helper for per-reading library entries.
- Manual database backup button with HMS timestamps in the library management modal.
- `skip_if_recent` parameter on `backup_database()` for startup vs manual distinction.

### Fixed
- `UnboundLocalError` when "Show All Readings" is checked (scoped `books` assignment to the correct branch).
- Reading number `#N` now only shown when a book has multiple readings displayed.
- Reading timeline Gantt on book detail filtered to the currently selected reading only.
- Palette selector hidden again after rename.

### Changed
- Project renamed from Ashinami to Librarium: all CSS custom properties (`--an-*` â†’ `--lb-*`), DB path, secret key, backup globs, cookie names, localStorage keys, page titles, logo, and batch/workspace files.
- `logo.png` and `favicon.ico` regenerated from `logo.svg`.

## [0.3.0] — 2026-03-25

### Added
- Series management with many-to-many `book_series` (list, detail, rename, delete).
- Multi-edition system: link/unlink editions, set primary edition.
- `draft` book status with grey badge, CSS variable, and i18n labels.
- Status timeline stacked area chart on the stats page with absolute/relative toggle.
- `_compute_status_timeline()` helper and `/api/status_timeline` endpoint.
- Re-read support: multiple readings per book with independent sessions and periods.
- Format, binding, and audio_format fields on books with conditional UI toggles.
- Copilot agent directives (`copilot-instructions.md`) and full `README.md`.

### Fixed
- Sessions/periods section scrolls into view after add/edit/delete on book detail.
- Add-form panels centered in viewport after redirect.
- Hidden inputs disabled in format toggle to prevent HTML5 validation failures on submit.
- Non-primary editions filtered from aggregate statistics (stats, activity, status timeline, yearly books).

## [0.2.0] — 2026-03-21

### Added
- Rich-text editing for book summaries and author biographies (allowlist-based HTML sanitiser).
- Subtitle field on books.

## [0.1.0] — 2026-03-19

### Added
- Complete Flask-based book library tracker replacing the Kivy prototype.
- Library management with card, cover, and list view modes.
- Reading session and period tracking with Gantt chart visualisation.
- 39-dimension rating system across 7 categories.
- Author directory with biography and photo support.
- Source/purchase location tracking.
- Global and yearly reading statistics with Chart.js.
- Activity dashboard with streaks, records, and trends.
- Re-reading support with independent session logs.
- 6 colour palettes (Orange, Mori, Hone, Kawara, Sora, Hinode).
- Internationalisation (English and Spanish).
- Automatic daily SQLite backups with integrity recovery.
- HEIF/AVIF image support via pillow-heif.
- Multi-library support with library switching.

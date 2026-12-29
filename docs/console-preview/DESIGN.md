# OpenCI review surfaces

Runs opens on the map. The map root summarizes one sorted page. Repository buttons collapse branches and carry counts and proportional outcome bars. Solid paths connect repositories. Dashed paths connect runs. The SVG follows the actual controls as they expand, wrap or resize. Keep the hierarchy and controls usable without the paths.

List presents the same page as an aligned table. Drift shows one latest check per target, ordered check tiles from older to latest and a separate execution status. A solid tile marks the latest check. A product-colored focus outline marks the selected one. Historical clean evidence stays muted. A successful execution alone cannot establish clean drift.

## Appearance

Each product pairs a mascot with the OpenCI name. The product selector keeps its native logo. Use 48 px artwork on the rail, 36 px on the compact header and 32 px below 366 px. The switcher selects the matching artwork and colors together.

| Product | Mark | Dark rail | Dark panel | Map root | Light rail |
| --- | --- | --- | --- | --- | --- |
| Terraform | Violet owl | `#181528` | `#2d2840` | Lavender | `#eeecf9` |
| Pulumi | Coral and gold hummingbird | `#1e1324` | `#35253a` | Coral | `#f4eaf6` |
| CloudFormation | Rose fox | `#1f141f` | `#362633` | Rose | `#faebf1` |

Both themes tint controls, selected states and map paths by product. The Pulumi selector uses a gold count with pink and violet details. Keep the shared execution and finding colors consistent. Use text and icons with every status.

Use Arial or Liberation Sans at 13–14 px in dark mode with a 26 px page title. Use the original Inter and product colors on light surfaces. IDs and code stay monospaced. The embedded fonts come from Fontsource Variable. Product marks come from SVG Logos via Iconify. The interface uses Lucide and locally drawn controls. Licenses ship with each build.

## Layout

At 1200 px and wider use a 228 px rail plus a divider, a 54 px utility header and 28 px content gutters. Panels have 16 px corners, form controls 12 px corners. Below 1200 px navigation moves above the work area. At 760 px and below keep the 49 px product and navigation row pinned and put sorting in Filters. Drift retains four 40 px check targets. Below 680 px the map stacks branches with shorter curved connections. The chat preview scrolls inside a 740 px frame.

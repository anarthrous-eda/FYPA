# 13. Importing an Allegro design

FYPA reads a Cadence Allegro board file (`.brd`) directly. No Allegro
installation is needed. Editor mode, Auto setup, the Sources & Sinks tab,
Scenarios, reports and Reload Design work as they do for an Altium design.

## 13.1 Which Allegro versions

| Board file from | What happens |
|-----------------|--------------|
| Allegro 16.0 to 17.5 | Read. 16.6, 17.2, 17.4 and 17.5 were tested on public boards; the other versions in that range were not. |
| Allegro 18.x and later | Refused, with the version named. |
| Older than 16.0 | Refused: open the board in Allegro 16.0 or later and save it first. |

Eagle also uses `.brd`. FYPA tells the two apart by the file's first bytes and
does not read Eagle boards.

## 13.2 Importing

1. In Allegro, update the dynamic shapes so their fill is current, and save
   the board. FYPA reads the filled copper saved in the file.
2. In FYPA, **File > Open Design...** (`Ctrl+O`) and pick the `.brd`. The
   command line takes it too: `python FYPA.py gui YourBoard.brd`.
3. Check the stack-up (**Settings** tab). See 13.4.
4. Set up sources and sinks in FYPA: place them on the board, use the Sources
   & Sinks tables, or run Auto setup. The setup is saved beside the board as
   `<Board>.fypa-setup.json`.

FYPA does not read the Allegro schematic, so `PDN_*` parameters cannot be set
there.

## 13.3 What FYPA reads

| From Allegro | Used as |
|--------------|---------|
| Tracks, arcs, vias (through, blind, buried) | Copper and layer connections |
| Filled shapes and their voids, teardrops, hatched shapes | Copper |
| Plane layers (negative artwork) | Copper: the plane shape less the antipads of other nets and the void lines |
| Pads, plated and unplated holes and slots | Pads, barrels, holes, at their exact outline |
| Cross-section | Copper and dielectric thickness, Dk and Df |
| Board outline and cut-outs | Board outline |
| Reference designator, device type, value, part number | Part values and Auto setup's recognition |

## 13.4 Known limits

- **Stack-up.** When the file's cross-section cannot be read, FYPA uses 1 oz
  copper on a 1.6 mm board and says so in Design issues. It also says so when
  the values are the ones a new Allegro board starts with, because the
  stack-up was then probably never filled in. Copper thickness sets the
  resistance, so check it against the fabricator's drawing.
- **Copper conductivity** in the cross-section is not used. FYPA uses its own
  setting.
- **Thermal reliefs on plane layers** are not drawn: a pin or via of the
  plane's own net joins it solidly, so the resistance of the spokes is left
  out. Reliefs in positive shapes are read as they were filled.
- **Plane layers** have not been compared with another reader or with
  Gerbers in FYPA.
- **Assembly variants**, silkscreen and 3D models are not read.
- More than 32 copper layers is refused.

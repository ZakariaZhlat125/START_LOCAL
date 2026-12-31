"""Conservative template reader for monospaced red Arabic-Indic serials."""
import numpy as np
from PIL import Image


def _runs(active):
    edges = np.flatnonzero(np.diff(np.r_[False, active, False]))
    return edges.reshape(-1, 2)


def _glyphs(image, *, aligned=False):
    red, green, blue = np.asarray(image, dtype=np.int16).transpose(2, 0, 1)
    ink = (red - np.maximum(green, blue) > 16) & (green < 195)
    bands = _runs(ink.sum(axis=1) >= 8)
    bands = [(a, b) for a, b in bands if b - a >= 7]
    if len(bands) != 1:
        return
    top, bottom = bands[0]
    row = ink[top:bottom]
    if aligned:
        # A dark table rule can have a red fringe from JPEG compression.
        # Only ignore ink outside a continuous rule near the left edge.
        rules = np.flatnonzero((green[:, :image.width // 4] < 180).mean(axis=0) > .52)
        if len(rules):
            row = row.copy()
            row[:, :rules[-1] + 3] = False
    columns = _runs(row.sum(axis=0) >= 2)
    if not 8 <= len(columns) <= 20:
        return
    if columns[0, 0] <= 1 or columns[-1, 1] >= image.width - 1 or top == 0 or bottom == image.height:
        return
    centers = columns.mean(axis=1)
    gaps = np.diff(centers)
    pitch = gaps.mean()
    if not (10 <= pitch <= 26 and .65 * pitch <= len(row) <= 1.5 * pitch
            and np.all(abs(gaps - pitch) < .3 * pitch)):
        return
    glyphs = []
    for (left, right), x in zip(columns, centers):
        ys = np.flatnonzero(row[:, left:right].any(axis=1))
        y = top + (ys[0] + ys[-1] + 1) / 2
        if abs(y - (top + bottom) / 2) > .3 * pitch:
            return
        box = (x - pitch * .48, y - pitch * .6, x + pitch * .48, y + pitch * .6)
        if aligned:
            if box[0] < 0 or box[1] < 0 or box[2] > image.width or box[3] > image.height:
                return
            gray = image.getchannel("G").resize((8, 10), Image.Resampling.BILINEAR, box=box)
        else:
            patch = image.crop(tuple(round(v) for v in box))
            gray = patch.getchannel("G").resize((8, 10), Image.Resampling.BILINEAR)
        glyphs.append(255. - np.asarray(gray, dtype=float))
    return np.array(glyphs)


# Each row represents one digit from ٠ through ٩, sampled from printed
# glyphs and averaged on an 8 x 10 grid. Hex intensities represent ink.
_TEMPLATES = (
    "00000000000000000012100000398300016ff610005ef61000268300000111000000000000000000",
    "00241000016a5100018fa200016ed300002ae6100016d7100004b710000297100001751000013200",
    "013224200398795105deec5103bfea30017eb510003bb3000018b300001593000003720000013100",
    "132254422887bb933bedffb329ffee9215dd873103ab4210017a3000004930000047200000241000",
    "0002520000268300015b820002aea41002afc510016c8200017c9510018ffa30015ab82000123210",
    "0000000000144200016cd92003aefe6115a9be9217daad8218efec5115aba6100123210000000000",
    "1343310017baa51028efe710149bc6100124a7100002aa300002ad6100018d710000385100001220",
    "242002424a7227a45ed43cc44cf86da317dcac51028dd920004ce6100029c4000015830000023100",
    "00362000016a5100018ea200029fd61015ccda302ac7be825db47eb35c724ba34831166212100121",
    "0149610003aec40005cdd61007ddd50005dfd5000269d8100113ab3000017c400000472000001210",
)
_REFERENCE = np.array([[int(n, 16) for n in row] for row in _TEMPLATES])
_REFERENCE = _REFERENCE / np.linalg.norm(_REFERENCE, axis=1, keepdims=True)


def read_digits(image: Image.Image) -> tuple[str, float] | None:
    """Return left-to-right digits and minimum cosine similarity as a percentage."""
    return _match(_glyphs(image)) or _match(_glyphs(image, aligned=True))


def _match(glyphs):
    if glyphs is None:
        return
    vectors = glyphs.reshape(len(glyphs), -1)
    scores = (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)) @ _REFERENCE.T
    ordered = np.sort(scores, axis=1)
    # Reject the entire string if even one glyph is weak or ambiguous.
    weakest = float(ordered[:, -1].min())
    if weakest < .90 or np.any(ordered[:, -1] - ordered[:, -2] < .025):
        return None
    return "".join(map(str, scores.argmax(axis=1))), round(100 * weakest, 2)

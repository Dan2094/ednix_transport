"""A square, readable browser-tab icon for the website.

Company logos are usually wide (a symbol followed by the name). Squeezed into a
16-32 px tab, the whole logo becomes an unreadable strip. When no favicon is
set in Transport Settings, this cuts the symbol out of the logo (the first block
of the logo, left of the name), centres it on a white rounded square and saves
it once as a public PNG. The PNG is made again only when the
logo changes.
"""

import hashlib
import os

import frappe

SIZE = 192
WHITE_LEVEL = 236  # pixels lighter than this on all channels count as background


def brand_favicon(logo_url: str | None) -> str | None:
	"""URL of the tab icon: the Favicon setting, else a square made from the logo."""
	custom = frappe.db.get_single_value("Transport Settings", "website_favicon")
	if custom:
		return custom
	if not logo_url:
		return None
	try:
		return _favicon_from_logo(logo_url)
	except Exception:
		frappe.log_error(
			title="Website favicon could not be made from the logo", message=frappe.get_traceback()
		)
		return logo_url


def _favicon_from_logo(logo_url: str) -> str:
	source = _public_file_path(logo_url)
	if not source:
		return logo_url  # not a public file of this site (external URL, private file)
	stamp = f"{logo_url}:{int(os.path.getmtime(source))}:{SIZE}:v1"
	name = f"edx-favicon-{hashlib.sha1(stamp.encode()).hexdigest()[:12]}.png"
	target = frappe.get_site_path("public", "files", name)
	if not os.path.exists(target):
		make_square_icon(source, target)
	return f"/files/{name}"


def _public_file_path(url: str) -> str | None:
	path = url.split("?", 1)[0]
	if not path.startswith("/files/"):
		return None
	root = os.path.realpath(frappe.get_site_path("public", "files"))
	full = os.path.realpath(os.path.join(root, path[len("/files/") :]))
	if not full.startswith(root + os.sep) or not os.path.isfile(full):
		return None
	return full


def make_square_icon(source: str, target: str, size: int = SIZE):
	from PIL import Image, ImageDraw

	with Image.open(source) as img:
		img = img.convert("RGBA")
	box = _symbol_box(img)
	if box:
		img = img.crop(box)
	# The symbol on a white rounded tile: clean edges on light and dark tab bars alike
	# (cutting a JPEG's white background out leaves a grey fringe).
	side = max(img.size)
	margin = max(1, round(side * 0.08))
	full = side + 2 * margin
	tile = Image.new("RGBA", (full, full), (255, 255, 255, 255))
	tile.alpha_composite(img, (margin + (side - img.width) // 2, margin + (side - img.height) // 2))
	icon = tile.resize((size, size), Image.LANCZOS)
	mask = Image.new("L", (size * 4, size * 4), 0)
	ImageDraw.Draw(mask).rounded_rectangle((0, 0, size * 4 - 1, size * 4 - 1), radius=size * 4 // 5, fill=255)
	icon.putalpha(mask.resize((size, size), Image.LANCZOS))
	tmp = f"{target}.tmp"
	icon.save(tmp, format="PNG", optimize=True)
	os.replace(tmp, target)


def _is_ink(pixel) -> bool:
	r, g, b, a = pixel
	return a > 24 and min(r, g, b) < WHITE_LEVEL


def _symbol_box(img) -> tuple[int, int, int, int] | None:
	"""Box of the logo's symbol: the first group of columns with ink, when it is roughly
	square and clearly narrower than the whole logo; otherwise the box of all the ink."""
	small = img.copy()
	small.thumbnail((400, 400))
	scale = img.width / small.width
	px = small.load()
	w, h = small.size
	cols = [any(_is_ink(px[x, y]) for y in range(h)) for x in range(w)]
	if not any(cols):
		return None

	runs, start, gap = [], None, 0
	min_gap = max(3, w // 40)
	for x, ink in enumerate(cols + [False] * min_gap):
		if ink:
			if start is None:
				start = x
			gap = 0
		elif start is not None:
			gap += 1
			if gap >= min_gap:
				runs.append((start, x - gap))
				start, gap = None, 0
	left, right = runs[0][0], runs[-1][1]

	def rows_with_ink(x0, x1):
		rows = [y for y in range(h) if any(_is_ink(px[x, y]) for x in range(x0, x1 + 1))]
		return rows[0], rows[-1]

	first = runs[0]
	if len(runs) > 1 and (first[1] - first[0]) < 0.6 * (right - left):
		top, bottom = rows_with_ink(*first)
		ratio = (first[1] - first[0] + 1) / (bottom - top + 1)
		if 0.5 <= ratio <= 2:
			left, right = first
		else:
			top, bottom = rows_with_ink(left, right)
	else:
		top, bottom = rows_with_ink(left, right)
	return (
		max(0, int(left * scale)),
		max(0, int(top * scale)),
		min(img.width, int((right + 1) * scale) + 1),
		min(img.height, int((bottom + 1) * scale) + 1),
	)

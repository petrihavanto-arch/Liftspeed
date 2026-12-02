import matplotlib.pyplot as plt
import numpy as np

# ─── Vector constants ───────────────────────────────────────
CITIES   = np.array(["Oslo", "Lisbon", "Cairo"])
QUARTERS = np.array(["Q1", "Q2", "Q3", "Q4"])
SALES    = np.array([[18, 26, 31, 22],
                     [27, 34, 45, 33],
                     [39, 42, 36, 48]])

# Color rules: (threshold, color) — evaluated top-to-bottom
THRESHOLDS = np.array([20, 30])
COLORS     = np.array(["#ef4444", "#eab308"])
DEFAULT_COLOR = "#22c55e"

# Bar geometry
DX, DY = 0.6, 0.5
# ────────────────────────────────────────────────────────────

fig = plt.figure(figsize=(8, 5.5))
ax = fig.add_subplot(projection="3d")

xpos, ypos = np.meshgrid(np.arange(len(QUARTERS)), np.arange(len(CITIES)))
xpos, ypos, dz = xpos.ravel(), ypos.ravel(), SALES.ravel()

bar_colors = np.select(
    [dz < THRESHOLDS[0], dz <= THRESHOLDS[1]],
    [COLORS[0], COLORS[1]],
    default=DEFAULT_COLOR
)

ax.bar3d(xpos, ypos, 0, DX, DY, dz, color=bar_colors, shade=True)

for x, y, val in zip(xpos, ypos, dz):
    ax.text(x + DX/2, y + DY/2, val + 1,
            str(val), ha='center', va='bottom', fontsize=9)

ax.set_xticks(np.arange(len(QUARTERS)) + DX/2, labels=QUARTERS)
ax.set_yticks(np.arange(len(CITIES)) + DY/2, labels=CITIES)
ax.set_zlabel("Sales ($k)")
ax.view_init(elev=25, azim=-55)

plt.savefig("chart.png", dpi=200, bbox_inches="tight")
plt.show()
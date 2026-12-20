# AutoClip Creator Pro — Stitch visual reference

Source: Stitch project 6871973078383334411. Screen HTML defines covered layouts; these shared rules guide uncovered screens. Preserve actual application data and actions.

- Canvas `#FFFDF7`, white surfaces, ink `#18181B`, secondary text `#52525B`, surface tint `#F7F3E3`, border `#E6DFC5`.
- Primary yellow `#FDE047`, hover `#FACC15`; selected surface `#FEF9C3`, selected text `#854D0E`; success `#15803D`, error `#B91C1C`.
- Inter / Noto Sans SC for UI and JetBrains Mono for technical metadata; 24px page titles, 16px section titles, 14px body, 12px metadata.
- A 56px white header has a yellow square brand mark, wordmark, contextual label and compact actions. Main content is capped at 1152px with 24px side padding.
- White panels use warm 1px borders, 16px outer corners, 8–12px controls and subtle shadows. Selection uses pale yellow fill and a warm border. Important actions use yellow, secondary actions white or dark neutral.
- Home uses a source and production workbench in two columns. Settings uses left navigation and a wider content column. Collapse columns on narrow screens.
- Keep feedback and failure states legible; do not invent data or unavailable features. The supplied screens are light; retain dark mode using equivalent surface hierarchy.
- The Stitch design system requires controls, evidence, source clips, shot ordering and parameter panels to be visible without disclosure controls. Apply this progressively while preserving the existing operations and accessibility.


## 交互和状态验收

- 鹅黄用于主要操作及选中底色；浅色键盘焦点用深金边，深色使用亮金边。检测正常才能使用绿色成功状态；未检测、取消、失败和禁用分别呈现，不能靠同色或同一句话表达。
- 窄窗必须可读候选标题、理由、区间和操作；可以从表格切为卡片，不能让关键信息只存在于零宽列。数字进度、异常触发条件和重试不遮内容。
- 默认模型直接显示当前用途面板，其他用途保留清晰摘要与切换。保留既有设置和原工作流，不强塞不适用的参数。
- 浅色是设计稿验收口径。保留应用现有可选深色主题的操作与层级；浅色证据不混入深色路线。主视频监看区可用暖深色，但时间、波形、图例和键盘操作必须可辨。

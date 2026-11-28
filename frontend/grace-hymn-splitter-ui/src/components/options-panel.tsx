import { Layers3, Music, Rows3, Type } from "lucide-react"

import { Field, FieldLabel } from "@/components/ui/field"
import { Switch } from "@/components/ui/switch"
import {
  ToggleGroup,
  ToggleGroupItem,
} from "@/components/ui/toggle-group"
import {
  useAppStore,
  type BoldMode,
  type ChorusMode,
  type LineSpacing,
} from "@/store/app-store"

export function OptionsPanel() {
  const boldMode = useAppStore((state) => state.boldMode)
  const keepMetadata = useAppStore((state) => state.keepMetadata)
  const lineSpacing = useAppStore((state) => state.lineSpacing)
  const chorusMode = useAppStore((state) => state.chorusMode)
  const setBoldMode = useAppStore((state) => state.setBoldMode)
  const setKeepMetadata = useAppStore((state) => state.setKeepMetadata)
  const setLineSpacing = useAppStore((state) => state.setLineSpacing)
  const setChorusMode = useAppStore((state) => state.setChorusMode)

  return (
    <section className="space-y-4">
      <div>
        <div className="text-xs font-medium tracking-[0.14em] text-muted-foreground uppercase">
          03
        </div>
        <h2 className="mt-1 text-xl font-semibold tracking-tight">制作选项</h2>
      </div>

      <div className="divide-y rounded-xl border bg-card px-4">
        <div className="flex items-center justify-between gap-4 py-4">
          <div className="flex items-center gap-2.5">
            <Type className="size-4 text-muted-foreground" />
            <span className="text-sm font-medium">歌词加粗</span>
          </div>
          <ToggleGroup
            type="single"
            value={boldMode}
            onValueChange={(value) => value && setBoldMode(value as BoldMode)}
            variant="outline"
            size="sm"
          >
            <ToggleGroupItem value="none">原样</ToggleGroupItem>
            <ToggleGroupItem value="light">轻度</ToggleGroupItem>
            <ToggleGroupItem value="strong">明显</ToggleGroupItem>
          </ToggleGroup>
        </div>

        <div className="flex items-center justify-between gap-4 py-4">
          <div className="flex items-center gap-2.5">
            <Rows3 className="size-4 text-muted-foreground" />
            <span className="text-sm font-medium">行间距</span>
          </div>
          <ToggleGroup
            type="single"
            value={lineSpacing}
            onValueChange={(value) =>
              value && setLineSpacing(value as LineSpacing)
            }
            variant="outline"
            size="sm"
          >
            <ToggleGroupItem value="compact">稍紧凑</ToggleGroupItem>
            <ToggleGroupItem value="normal">正常</ToggleGroupItem>
            <ToggleGroupItem value="relaxed">稍稀疏</ToggleGroupItem>
          </ToggleGroup>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-4">
          <div className="flex items-center gap-2.5">
            <Music className="size-4 text-muted-foreground" />
            <span className="text-sm font-medium" id="chorus-mode">副歌排版</span>
          </div>
          <ToggleGroup
            aria-labelledby="chorus-mode"
            type="single"
            value={chorusMode}
            onValueChange={(value) => value && setChorusMode(value as ChorusMode)}
            variant="outline"
            size="sm"
          >
            <ToggleGroupItem value="separate">副歌单独一张</ToggleGroupItem>
            <ToggleGroupItem value="attached">每段附副歌</ToggleGroupItem>
          </ToggleGroup>
        </div>

        <Field orientation="horizontal" className="py-4">
          <div className="flex items-center gap-2.5">
            <Layers3 className="size-4 text-muted-foreground" />
            <FieldLabel htmlFor="keep-metadata">
              只保留第一页的标题信息
            </FieldLabel>
          </div>
          <Switch
            id="keep-metadata"
            checked={keepMetadata}
            onCheckedChange={setKeepMetadata}
          />
        </Field>
      </div>
    </section>
  )
}

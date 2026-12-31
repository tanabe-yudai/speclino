import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'

/** トークンの失効の確認。token が null の間は閉じている。 */
export function RevokeTokenDialog({
  token,
  consequence,
  onCancel,
  onConfirm,
}: {
  token: { name: string } | null
  /** 失効すると何ができなくなるか */
  consequence: string
  onCancel: () => void
  onConfirm: () => void
}) {
  return (
    <Dialog open={token !== null} onOpenChange={(open) => !open && onCancel()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>「{token?.name}」を失効させますか？</DialogTitle>
          <DialogDescription>{consequence}元には戻せません。</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <DialogClose asChild>
            <Button variant="secondary">やめる</Button>
          </DialogClose>
          <Button variant="destructive" onClick={onConfirm}>
            失効させる
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

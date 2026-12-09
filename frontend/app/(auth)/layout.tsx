export default function AuthLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="min-h-screen w-full overflow-x-hidden bg-[#0a0a0b] text-zinc-100">
      {children}
    </div>
  )
}

'use client'

import React, { useState, Suspense } from "react"
import { AuthGate } from "@/components/auth/auth-gate"
import { SidebarNew } from "@/components/layout/sidebar-new"
import { NavbarNew } from "@/components/layout/navbar-new"
import { PublishOtpDialog } from "@/components/publish/publish-otp-dialog"
import { Sheet, SheetContent } from "@/components/ui/sheet"

export function AppShell({ children }: { children: React.ReactNode }) {
  const [collapsed, setCollapsed] = useState(false)
  const [mobileNavOpen, setMobileNavOpen] = useState(false)

  return (
    <AuthGate>
      <div className="app-theme-root relative flex h-screen w-screen overflow-hidden bg-background text-foreground selection:bg-foreground/20 selection:text-foreground md:min-h-screen md:w-full">
      {/* Animated Background */}
      <div className="fixed inset-0 z-0">
        {/* Grid Pattern */}
        <div className="absolute inset-0 bg-[linear-gradient(to_right,hsl(var(--foreground)/0.07)_1px,transparent_1px),linear-gradient(to_bottom,hsl(var(--foreground)/0.07)_1px,transparent_1px)] bg-[size:24px_24px]" />
        {/* Radial Gradient (White/Silver) */}
        <div className="absolute inset-0 bg-[radial-gradient(circle_800px_at_50%_-30%,hsl(var(--foreground)/0.07),transparent)]" />
      </div>

      {/* Desktop sidebar */}
      <div className="hidden md:flex">
        <Suspense fallback={<div className="z-20 h-screen w-[280px] border-r border-white/10 bg-black" />}>
          <SidebarNew collapsed={collapsed} setCollapsed={setCollapsed} className="z-20" />
        </Suspense>
      </div>

      {/* Mobile sidebar (sheet) */}
      <div className="md:hidden">
        <Sheet open={mobileNavOpen} onOpenChange={setMobileNavOpen}>
          <SheetContent side="left" className="p-0 bg-black border-white/10">
            <Suspense fallback={<div className="h-screen w-[280px] bg-black" />}>
              <SidebarNew
                collapsed={false}
                setCollapsed={() => { }}
                showCollapseToggle={false}
                onNavigate={() => setMobileNavOpen(false)}
                className="border-r border-white/5"
              />
            </Suspense>
          </SheetContent>
        </Sheet>
      </div>

      <div className="relative z-10 flex flex-1 flex-col overflow-hidden min-w-0">
        <Suspense fallback={<div className="h-16 border-b border-white/10 bg-black/40" />}>
          <NavbarNew onMenuClick={() => setMobileNavOpen(true)} />
        </Suspense>
        <main className="relative min-h-0 flex-1 overflow-y-auto p-0">
          <Suspense fallback={null}>
            <div className="mx-auto h-full min-h-0 w-full animate-in fade-in slide-in-from-bottom-4 duration-700">
              {children}
            </div>
          </Suspense>
        </main>
      </div>
      <PublishOtpDialog />
      </div>
    </AuthGate>
  )
}

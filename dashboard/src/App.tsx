import { useState } from 'react'
import { Link, NavLink, Route, Routes } from 'react-router'
import { InvestigateDialog } from './components/InvestigateDialog'
import { Evals } from './pages/Evals'
import { Incident } from './pages/Incident'
import { Incidents } from './pages/Incidents'

const NAV = 'text-neutral-600 aria-[current]:font-medium aria-[current]:text-inherit dark:text-neutral-400'

export default function App() {
  const [investigating, setInvestigating] = useState(false)
  return (
    <>
      <header className="border-b border-neutral-200 bg-white dark:border-neutral-800 dark:bg-neutral-900">
        <div className="mx-auto flex h-14 max-w-[1200px] items-center gap-6 px-4 text-sm">
          <Link to="/" className="text-base font-semibold">
            OpsPilot
          </Link>
          <nav className="flex gap-4">
            <NavLink to="/" end className={NAV}>
              Incidents
            </NavLink>
            <NavLink to="/evals" className={NAV}>
              Evals
            </NavLink>
          </nav>
          <button
            type="button"
            onClick={() => setInvestigating(true)}
            className="ml-auto rounded bg-blue-700 px-3 py-1.5 font-medium text-white"
          >
            Investigate
          </button>
        </div>
      </header>
      <main className="mx-auto max-w-[1200px] px-4 py-6">
        <Routes>
          <Route path="/" element={<Incidents />} />
          <Route path="/incidents/:id" element={<Incident />} />
          <Route path="/evals/:runId?" element={<Evals />} />
          <Route path="*" element={<p>This page does not exist.</p>} />
        </Routes>
      </main>
      {investigating && <InvestigateDialog onClose={() => setInvestigating(false)} />}
    </>
  )
}

import type { Metadata } from "next";
import { GoalDashboard } from "./goal-dashboard";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Goals | AEO Engineering OS" };

export default function GoalsPage() {
  return <GoalDashboard />;
}

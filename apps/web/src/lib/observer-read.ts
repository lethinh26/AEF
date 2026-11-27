import { headers } from "next/headers";
import { observerRead } from "./observer-transport";

// This module is used only by Server Components; tokens never become props.
export async function readObserver<T>(path: string): Promise<T | null> {
  return observerRead<T>(await headers(), path);
}

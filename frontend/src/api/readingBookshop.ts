import { request } from "./client";

export interface BookWish {
  id: string;
  title: string;
  author: string;
  edition: string;
  reason: string;
  url_hint: string;
  created_at: string;
}

export interface FulfilledBookWish extends BookWish {
  received_at: string;
  book_id: string | null;
  book_title: string;
  book_author: string;
  source: string;
  source_name?: string;
  can_open: boolean;
  space_id: string | null;
}

export interface BookshopSourceInfo {
  source: string;
  name: string;
  scope: string;
  formats: string[];
  license: string;
  samples: Array<{ source: string; work_id: string; title: string; author: string; alias?: string }>;
}

export interface BookshopSnapshot {
  wishes: BookWish[];
  fulfilled_wishes?: FulfilledBookWish[];
  recommendations: Array<{ title: string; author: string; reason: string; created_at: string }>;
  recent: Array<{
    book_id: string;
    space_id: string;
    title: string;
    author: string;
    source: string;
    source_name?: string;
    work_id?: string;
    edition?: string;
    received_at: string;
    can_open?: boolean;
    journey?: { wished_at: string | null; accepted_at: string | null; opened_at: string | null };
  }>;
  sources?: BookshopSourceInfo[];
  catalog: Array<{ title: string; author: string; work_id: string }>;
}

export function getBookshop(persona: string) {
  return request<BookshopSnapshot>(`/reading/bookshop?persona_id=${encodeURIComponent(persona)}`);
}

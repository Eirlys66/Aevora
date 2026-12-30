import { useEffect, useState } from "react";
import { fetchReadingBinaryUrl } from "../../api/reading";

export function useReadingObjectUrl(path: string | null): string | null {
  const [url, setUrl] = useState<string | null>(null);

  useEffect(() => {
    if (!path) {
      setUrl(null);
      return;
    }
    const controller = new AbortController();
    let created: string | null = null;
    fetchReadingBinaryUrl(path, controller.signal)
      .then((objectUrl) => {
        created = objectUrl;
        setUrl(objectUrl);
      })
      .catch(() => {
        setUrl(null);
      });
    return () => {
      controller.abort();
      if (created) URL.revokeObjectURL(created);
    };
  }, [path]);

  return url;
}

export function ReadingCover({
  bookId,
  hasCover,
  title,
}: {
  bookId: string;
  hasCover: boolean;
  title: string;
}) {
  const src = useReadingObjectUrl(hasCover ? `/reading/books/${encodeURIComponent(bookId)}/cover` : null);
  return (
    <div className="rr-cover">
      {src ? <img src={src} alt={`${title}封面`} /> : <span>{title.slice(0, 14)}</span>}
    </div>
  );
}

export function ReadingInlineImage({ resourceId, alt }: { resourceId: string; alt: string }) {
  const src = useReadingObjectUrl(`/reading/resources/${encodeURIComponent(resourceId)}`);
  if (!src) return null;
  return <img className="rr-inline-img" src={src} alt={alt || "书中插图"} />;
}

export function useCustomFontFace(fontId: string | null): string | null {
  const [familyName, setFamilyName] = useState<string | null>(null);

  useEffect(() => {
    if (!fontId) {
      setFamilyName(null);
      return;
    }
    const controller = new AbortController();
    let objectUrl: string | null = null;
    let face: FontFace | null = null;
    const fam = `aevora-reading-font-${fontId}`;
    fetchReadingBinaryUrl(`/reading/fonts/${encodeURIComponent(fontId)}/file`, controller.signal)
      .then(async (url) => {
        objectUrl = url;
        face = new FontFace(fam, `url(${url})`);
        await face.load();
        document.fonts.add(face);
        setFamilyName(fam);
      })
      .catch(() => {
        setFamilyName(null);
      });
    return () => {
      controller.abort();
      if (face) document.fonts.delete(face);
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [fontId]);

  return familyName;
}

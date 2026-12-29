import { Link, useParams } from "react-router-dom";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { PublicNav, Footer } from "../components/Chrome.jsx";
import { readingTime } from "../posts/index.js";
import { usePosts } from "../posts/context.jsx";
import Comments from "../components/Comments.jsx";
import { useSeo } from "../seo.js";
import { HIKMAH_ORG, KOYRACLOUD_ORG } from "../seoEntities.js";

const SITE = "https://koyracloud.com";

// Payload bodies are untrusted markdown. react-markdown never renders raw HTML
// (no rehype-raw); on top of that only http(s)/mailto/relative/anchor URLs pass,
// and images must be https.
const safeUrl = (u) => (/^(https?:|mailto:|\/(?!\/)|#)/i.test(u) ? u : "");
function SafeImg({ src, alt }) {
  return /^https:\/\//i.test(src || "") ? <img src={src} alt={alt || ""} loading="lazy" /> : null;
}

export default function BlogPost() {
  const { slug } = useParams();
  const posts = usePosts();
  const post = posts.find((p) => p.slug === slug);

  if (!post) {
    return (
      <div className="grid-bg min-h-screen">
        <PublicNav />
        <div className="max-w-3xl mx-auto px-6 py-24 text-center">
          <h1 className="font-display text-3xl mb-4">Post not found</h1>
          <Link to="/blog" className="text-acid no-underline hover:underline">← Back to the blog</Link>
        </div>
        <Footer />
      </div>
    );
  }

  const url = `${SITE}/blog/${post.slug}`;
  const jsonLd = {
    "@context": "https://schema.org",
    "@type": "BlogPosting",
    headline: post.title,
    description: post.description,
    datePublished: post.date,
    dateModified: post.updated || post.date,
    author: post.author ? { "@type": "Person", name: post.author } : HIKMAH_ORG,
    publisher: KOYRACLOUD_ORG,
    mainEntityOfPage: url,
    url,
  };
  const jsonLdAll = post.faq
    ? [jsonLd, { "@context": "https://schema.org", "@type": "FAQPage",
        mainEntity: post.faq.map((f) => ({ "@type": "Question", name: f.question,
          acceptedAnswer: { "@type": "Answer", text: f.answer } })) }]
    : jsonLd;

  return (
    <div className="grid-bg min-h-screen">
      <PublicNav />
      <SeoHead post={post} url={url} jsonLd={jsonLdAll} />
      <article className="max-w-3xl mx-auto px-6 py-16">
        <Link to="/blog" className="mono text-xs text-[var(--color-muted)] hover:text-[var(--color-fg)] no-underline">
          ← Blog
        </Link>
        <div className="flex items-center gap-3 mt-6 mb-4">
          <span className="mono text-xs text-acid border border-[var(--color-line)] rounded px-2 py-0.5">{post.tag}</span>
          <span className="mono text-xs text-[var(--color-muted)]">{post.date}</span>
          <span className="mono text-xs text-[var(--color-muted)]">· {readingTime(post.body)} min read</span>
        </div>
        <h1 className="font-display text-4xl leading-tight mb-8">{post.title}</h1>
        <div className="prose">
          <Markdown remarkPlugins={[remarkGfm]} urlTransform={safeUrl} components={{ img: SafeImg }}>{post.body}</Markdown>
        </div>
        <Related post={post} posts={posts} />
        <Comments pageKey={url} pageTitle={post.title} />
        <PostFooter />
        <Link to="/blog" className="text-acid no-underline hover:underline mono text-xs">← All posts</Link>
      </article>
      <Footer />
    </div>
  );
}

// Up to three links to other posts, so every post links onward inside the blog.
// A post's own `related` slugs (posts/index.js) come first; the newest other
// posts fill the rest, which is also what a Payload post with no list gets.
function Related({ post, posts }) {
  const bySlug = new Map(posts.map((p) => [p.slug, p]));
  const picked = (post.related || []).map((s) => bySlug.get(s)).filter((p) => p && p.slug !== post.slug);
  const rest = posts.filter((p) => p.slug !== post.slug && !picked.includes(p));
  const list = [...picked, ...rest].slice(0, 3);
  if (!list.length) return null;
  return (
    <nav aria-label="Related posts" className="mt-14">
      <h2 className="font-display text-xl mb-4">Related posts</h2>
      <ul className="space-y-3">
        {list.map((p) => (
          <li key={p.slug}>
            <Link to={`/blog/${p.slug}`} className="text-acid no-underline hover:underline">{p.title}</Link>
            <span className="block text-sm text-[var(--color-muted)] leading-relaxed">{p.description}</span>
          </li>
        ))}
      </ul>
    </nav>
  );
}

// Per-post conversion footer: the "if you liked this, star the repo" nudge that
// turns a shared post into a GitHub star, plus the Hikmah byline for brand reach.
function PostFooter() {
  return (
    <div className="mt-14 mb-10">
      <div className="card p-7">
        <div className="font-display text-xl mb-1.5">koyracloud is open source</div>
        <p className="text-[var(--color-muted)] leading-relaxed mb-5">
          A self-hosted PaaS for your Docker Swarm — connect a repo, it builds an image
          and runs it behind HTTPS. If this was useful, a star helps other people find it.
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <a href="https://github.com/hikmahtech/koyracloud" target="_blank" rel="noreferrer"
             className="btn btn-primary no-underline">★ Star on GitHub</a>
          <a href="/docs" className="btn btn-ghost no-underline">Read the docs</a>
        </div>
      </div>
      <p className="mono text-xs text-[var(--color-muted)] mt-5">
        Built and maintained by{" "}
        <a href="https://hikmahtechnologies.com" target="_blank" rel="noreferrer"
           className="text-acid no-underline hover:underline">Hikmah Technologies</a>
        {" "}· running in production for real client apps.
      </p>
    </div>
  );
}

// Small wrapper so the SEO hook runs with the resolved post (keeps the early
// return above hook-free and the rules-of-hooks happy).
function SeoHead({ post, url, jsonLd }) {
  useSeo({
    title: post.metaTitle || `${post.title} — koyracloud`,
    description: post.metaDescription || post.description,
    canonical: url,
    jsonLd,
  });
  return null;
}

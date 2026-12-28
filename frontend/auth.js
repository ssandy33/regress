import NextAuth from "next-auth";
import GitHub from "next-auth/providers/github";
import { SignJWT } from "jose";
import {
  accessTokenExpiry,
  createAccessPolicy,
  isPastHardExpiry,
} from "@/utils/accessPolicy";

const accessPolicy = createAccessPolicy({
  ALLOWED_USERS: process.env.ALLOWED_USERS,
  READONLY_USERS: process.env.READONLY_USERS,
});

const nowInSeconds = () => Math.floor(Date.now() / 1000);

// Operator-facing startup warning (issue #335): NEXTAUTH_SECRET alone enables
// the middleware auth gate, so the sign-in page renders — but without GITHUB_ID
// /GITHUB_SECRET the GitHub button would hand off with an empty client_id and
// 404 on GitHub. Surface the half-configured state in the logs so it is
// self-explanatory rather than a silent failure. The in-page message (see
// app/auth/signin) handles the end-user side.
if (
  process.env.NEXTAUTH_SECRET &&
  !(process.env.GITHUB_ID && process.env.GITHUB_SECRET)
) {
  console.warn(
    "[auth] NEXTAUTH_SECRET is set but GITHUB_ID/GITHUB_SECRET are missing — " +
      "GitHub sign-in is disabled until both are configured (issue #335).",
  );
}

export const { handlers, signIn, signOut, auth } = NextAuth({
  trustHost: true,
  providers: [
    GitHub({
      clientId: process.env.GITHUB_ID,
      clientSecret: process.env.GITHUB_SECRET,
    }),
  ],
  session: { strategy: "jwt" },
  pages: {
    signIn: "/auth/signin",
  },
  callbacks: {
    authorized({ auth }) {
      // Used by middleware — redirect to sign-in if not authenticated
      return !!auth?.user;
    },
    async signIn({ profile }) {
      return accessPolicy.isAllowed(profile?.login);
    },
    async jwt({ token, profile }) {
      if (profile) {
        token.username = profile.login;
        token.avatar = profile.avatar_url;
      }
      // Returning null ends the session and clears its cookie.
      if (isPastHardExpiry(token, nowInSeconds())) return null;
      return token;
    },
    async session({ session, token }) {
      session.user.username = token.username;
      session.user.image = token.avatar;
      session.user.isReadOnly = accessPolicy.isReadOnly(token.username);

      // Create a simple HS256 JWT the FastAPI backend can verify
      const secret = new TextEncoder().encode(process.env.NEXTAUTH_SECRET);
      session.accessToken = await new SignJWT({
        sub: token.sub,
        username: token.username,
      })
        .setProtectedHeader({ alg: "HS256" })
        .setIssuedAt()
        .setExpirationTime(accessTokenExpiry(token, nowInSeconds()))
        .sign(secret);

      return session;
    },
  },
});

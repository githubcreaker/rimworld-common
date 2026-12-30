using System.Collections.Generic;

namespace ValeFixtures
{
    // A plain comment with qqone in it.
    /// <summary>
    /// A summary with qqtwo, then <see cref="List{T}"/> and qqthree after the tag.
    /// </summary>
    /// <param name="zzname">The value, with qqfour inside the parameter's description.</param>
    /// <returns>Something with qqfive in the description of the result.</returns>
    /// <remarks>Code like <c>zzcode</c> isn't checked, but qqsix after it is.</remarks>
    public static class Comments
    {
        /* A block comment with qqseven,
         * a second line with qqeight,
           and a third line without a star, with qqnine. */
        public static int Value(int zzname) => zzname; // qqten after code
        /* qqeleven */ public static int Two() => 2; // qqtwelve after a block comment
        /// <summary>Uses <paramref name="zzx"/> and qqthirteen.</summary>
        public static int Three(int zzx) => zzx /* qqfourteen */ + 1;
        //qqfifteen right after the slashes
        ///qqsixteen right after three slashes
        // A “curly” quote in a comment, with qqseventeen.
    }
}

// Hot training kernel: per-region OLS via accumulated normal equations.
// Each edge is counted exactly once in its owner region; owner == -1 skips it.
#include <cmath>
#include <cstdint>
#include <cstring>
#include <algorithm>
#include <thread>
#include <vector>

struct Acc {
    double A[25];
    double b[5];
    int64_t n;
    Acc() { clear(); }
    void clear() { std::memset(A, 0, sizeof(A)); std::memset(b, 0, sizeof(b)); n = 0; }
    void add(const double* x, double y) {
        for (int i = 0; i < 5; ++i) {
            for (int j = i; j < 5; ++j) A[i * 5 + j] += x[i] * x[j];
            b[i] += x[i] * y;
        }
        ++n;
    }
    void merge(const Acc& o) {
        for (int i = 0; i < 25; ++i) A[i] += o.A[i];
        for (int i = 0; i < 5; ++i) b[i] += o.b[i];
        n += o.n;
    }
};

static bool solve5(const double* Asrc, const double* bsrc, double* x) {
    double M[5][6];
    for (int i = 0; i < 5; ++i) {
        for (int j = 0; j < 5; ++j) M[i][j] = (i <= j) ? Asrc[i * 5 + j] : Asrc[j * 5 + i];
        M[i][5] = bsrc[i];
    }
    for (int c = 0; c < 5; ++c) {
        int p = c;
        for (int r = c + 1; r < 5; ++r)
            if (std::fabs(M[r][c]) > std::fabs(M[p][c])) p = r;
        if (std::fabs(M[p][c]) < 1e-12) return false;
        if (p != c)
            for (int j = c; j <= 5; ++j) std::swap(M[p][j], M[c][j]);
        double d = M[c][c];
        for (int j = c; j <= 5; ++j) M[c][j] /= d;
        for (int r = 0; r < 5; ++r) {
            if (r == c) continue;
            double f = M[r][c];
            if (f == 0.0) continue;
            for (int j = c; j <= 5; ++j) M[r][j] -= f * M[c][j];
        }
    }
    for (int i = 0; i < 5; ++i) x[i] = M[i][5];
    return true;
}

extern "C" int fit_regions(
        int64_t n, int k,
        const int32_t* owner,
        const double* X,
        const double* y,
        int nthreads,
        double* coef,
        int64_t* counts) {
    if (nthreads < 1) nthreads = 1;
    if (nthreads > 4) nthreads = 4;
    int T = std::min<int64_t>(nthreads, std::max<int64_t>(1, n));
    std::vector<std::vector<Acc>> thr(T, std::vector<Acc>(k));
    auto worker = [&](int t, int64_t lo, int64_t hi) {
        double x[5];
        x[4] = 1.0;
        auto& acc = thr[t];
        for (int64_t e = lo; e < hi; ++e) {
            int r = owner[e];
            if (r < 0) continue;
            const double* xr = X + 4 * e;
            x[0] = xr[0]; x[1] = xr[1]; x[2] = xr[2]; x[3] = xr[3];
            acc[r].add(x, y[e]);
        }
    };
    std::vector<std::thread> pool;
    int64_t chunk = (n + T - 1) / T;
    for (int t = 0; t < T; ++t) {
        int64_t lo = t * chunk, hi = std::min<int64_t>(n, lo + chunk);
        if (lo >= hi) break;
        if (t == 0) worker(0, lo, hi);
        else pool.emplace_back(worker, t, lo, hi);
    }
    for (auto& th : pool) th.join();
    for (int t = 1; t < T; ++t)
        for (int r = 0; r < k; ++r) thr[0][r].merge(thr[t][r]);
    int rc = 0;
    for (int r = 0; r < k; ++r) {
        counts[r] = thr[0][r].n;
        if (!solve5(thr[0][r].A, thr[0][r].b, coef + 5 * r)) rc = 1;
    }
    return rc;
}
